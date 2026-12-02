/**
 * Procurement Documents Panel for Purchase Request Detail (/procurement/:requestId) — Paket 3D-2.
 *
 * Security & Contract invariants:
 * - Lists documents via GET /api/v1/requests/{requestId}/documents.
 * - Upload (POST /requests/{requestId}/documents) uses raw FormData (never JSON Content-Type).
 * - Client warns above 10 MiB / non-PDF/PNG/JPEG, while authoritative validation stays on backend.
 * - Metadata update (PATCH /documents/{id}/metadata) and deactivation (POST /documents/{id}/deactivate)
 *   are strictly restricted to owner on DRAFT/NEEDS_REVISION requests and send `expected_request_version`.
 * - Every successful upload/metadata/deactivate refreshes request detail & evaluations because backend
 *   increments PurchaseRequest.version.
 * - Download uses authenticated Blob fetch (downloadDocumentBlob + triggerBrowserBlobDownload) and is
 *   strictly hidden for system_admin (backend returns 403 INSUFFICIENT_ROLE).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  Ban,
  Download,
  Edit3,
  FileText,
  Paperclip,
  Upload,
} from "lucide-react";
import { useRef, useState } from "react";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../ui/Feedback";
import { useToast } from "../ui/Toast";
import { ApiError, triggerBrowserBlobDownload } from "../../lib/apiClient";
import {
  DOCUMENT_METADATA_SOURCE_LABEL,
  DOCUMENT_TYPE_LABEL,
  formatDateTimeTr,
  formatDateTr,
  formatFileSizeTr,
  formatMoneyTr,
} from "../../lib/formatters";
import {
  deactivateDocument,
  downloadDocumentBlob,
  listRequestDocuments,
  updateDocumentMetadata,
  uploadRequestDocument,
} from "../../lib/procurementApi";
import type { CurrencyCode, DocumentRead, DocumentType } from "../../types/api";
import { normalizeDecimalInput } from "./PurchaseRequestForm";

const MAX_CLIENT_UPLOAD_BYTES = 10 * 1024 * 1024; // 10 MiB (mirrors Settings.MAX_UPLOAD_BYTES default)
const DECIMAL_RE = /^\d+(?:[.,]\d{1,2})?$/;

const DOC_TYPE_OPTIONS: Array<{ value: DocumentType; label: string }> = [
  { value: "QUOTE", label: "Teklif (QUOTE)" },
  { value: "INVOICE", label: "Fatura (INVOICE)" },
  { value: "SPEC", label: "Teknik Şartname (SPEC)" },
  { value: "CONTRACT", label: "Sözleşme (CONTRACT)" },
  { value: "OTHER", label: "Diğer (OTHER)" },
];

export interface ProcurementDocumentsPanelProps {
  requestId: string;
  requestVersion: number;
  canManageDocuments: boolean;
  isSystemAdmin: boolean;
  onRequestMutated: () => Promise<void>;
  onVersionConflict: () => void;
}

export function ProcurementDocumentsPanel({
  requestId,
  requestVersion,
  canManageDocuments,
  isSystemAdmin,
  onRequestMutated,
  onVersionConflict,
}: ProcurementDocumentsPanelProps) {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  // Upload form state
  const [showUploadForm, setShowUploadForm] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [fileClientWarning, setFileClientWarning] = useState<string | null>(null);
  const [uploadFormError, setUploadFormError] = useState<string | null>(null);
  const [uploadDocType, setUploadDocType] = useState<DocumentType>("QUOTE");
  const [uploadDocNumber, setUploadDocNumber] = useState("");
  const [uploadTaxId, setUploadTaxId] = useState("");
  const [uploadAmount, setUploadAmount] = useState("");
  const [uploadCurrency, setUploadCurrency] = useState<CurrencyCode | "">("");
  const [uploadDocDate, setUploadDocDate] = useState("");
  const [uploadValidUntil, setUploadValidUntil] = useState("");
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // Edit metadata state
  const [editingDoc, setEditingDoc] = useState<DocumentRead | null>(null);
  const [editDocType, setEditDocType] = useState<DocumentType>("QUOTE");
  const [editDocNumber, setEditDocNumber] = useState("");
  const [editTaxId, setEditTaxId] = useState("");
  const [editAmount, setEditAmount] = useState("");
  const [editCurrency, setEditCurrency] = useState<CurrencyCode | "">("");
  const [editDocDate, setEditDocDate] = useState("");
  const [editValidUntil, setEditValidUntil] = useState("");
  const [editFormError, setEditFormError] = useState<string | null>(null);

  // Deactivate state
  const [deactivateTarget, setDeactivateTarget] = useState<DocumentRead | null>(null);
  const [deactivateReason, setDeactivateReason] = useState("");
  const [deactivateReasonErr, setDeactivateReasonErr] = useState<string | null>(null);
  const [confirmDeactivateOpen, setConfirmDeactivateOpen] = useState(false);

  // Download state
  const [downloadingDocId, setDownloadingDocId] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<unknown>(null);

  const actionInFlightRef = useRef(false);

  const documentsQuery = useQuery({
    queryKey: ["procurement", "documents", requestId],
    queryFn: () => listRequestDocuments(requestId),
    enabled: Boolean(requestId),
  });

  async function refreshAfterDocMutation() {
    await queryClient.invalidateQueries({ queryKey: ["procurement", "documents", requestId] });
    await onRequestMutated();
  }

  function handlePotentialConflict(err: unknown) {
    if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
      onVersionConflict();
      void refreshAfterDocMutation();
    }
  }

  const uploadMutation = useMutation({
    mutationFn: async () => {
      if (!selectedFile) throw new Error("Dosya seçilmedi.");
      const normAmount = uploadAmount.trim() ? normalizeDecimalInput(uploadAmount) : null;
      return uploadRequestDocument(requestId, {
        file: selectedFile,
        doc_type: uploadDocType,
        document_number: uploadDocNumber.trim() || null,
        vendor_tax_id_declared: uploadTaxId.trim() || null,
        document_amount: normAmount,
        document_currency: uploadCurrency || null,
        document_date: uploadDocDate || null,
        valid_until: uploadValidUntil || null,
      });
    },
    onSuccess: async (doc) => {
      setShowUploadForm(false);
      setSelectedFile(null);
      setFileClientWarning(null);
      setUploadFormError(null);
      setUploadDocNumber("");
      setUploadTaxId("");
      setUploadAmount("");
      setUploadCurrency("");
      setUploadDocDate("");
      setUploadValidUntil("");
      if (fileInputRef.current) fileInputRef.current.value = "";
      pushToast(
        "success",
        `"${doc.original_filename_sanitized}" yüklendi ve talep sürümü güncellendi.`
      );
      await refreshAfterDocMutation();
    },
    onError: (err) => {
      handlePotentialConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const metadataMutation = useMutation({
    mutationFn: async () => {
      if (!editingDoc) throw new Error("Belge seçilmedi.");
      const normAmount = editAmount.trim() ? normalizeDecimalInput(editAmount) : null;
      return updateDocumentMetadata(editingDoc.id, {
        expected_request_version: requestVersion,
        doc_type: editDocType,
        document_number: editDocNumber.trim() || null,
        vendor_tax_id_declared: editTaxId.trim() || null,
        document_amount: normAmount,
        document_currency: editCurrency || null,
        document_date: editDocDate || null,
        valid_until: editValidUntil || null,
      });
    },
    onSuccess: async (updated) => {
      setEditingDoc(null);
      setEditFormError(null);
      pushToast("success", `"${updated.original_filename_sanitized}" üst verileri güncellendi.`);
      await refreshAfterDocMutation();
    },
    onError: (err) => {
      handlePotentialConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const deactivateMutation = useMutation({
    mutationFn: async (params: { docId: string; reason: string }) =>
      deactivateDocument(params.docId, {
        expected_request_version: requestVersion,
        reason: params.reason,
      }),
    onSuccess: async (doc) => {
      setConfirmDeactivateOpen(false);
      setDeactivateTarget(null);
      setDeactivateReason("");
      setDeactivateReasonErr(null);
      pushToast("success", `"${doc.original_filename_sanitized}" pasifleştirildi.`);
      await refreshAfterDocMutation();
    },
    onError: (err) => {
      setConfirmDeactivateOpen(false);
      handlePotentialConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  function handleFileChange(file: File | null) {
    setSelectedFile(file);
    setUploadFormError(null);
    if (!file) {
      setFileClientWarning(null);
      return;
    }
    const lower = file.name.toLowerCase();
    const validExt =
      lower.endsWith(".pdf") ||
      lower.endsWith(".png") ||
      lower.endsWith(".jpg") ||
      lower.endsWith(".jpeg");
    if (file.size > MAX_CLIENT_UPLOAD_BYTES) {
      setFileClientWarning(
        `Uyarı: Seçilen dosya (${formatFileSizeTr(file.size)}) 10 MiB sınırını aşıyor. Sunucu bu dosyayı reddedebilir.`
      );
    } else if (!validExt) {
      setFileClientWarning(
        "Uyarı: Yalnızca PDF, PNG ve JPEG uzantıları desteklenir; kesin içerik doğrulaması sunucuda yapılır."
      );
    } else {
      setFileClientWarning(null);
    }
  }

  function validateOptionalPositiveDecimal(raw: string): string | null {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const norm = normalizeDecimalInput(trimmed);
    if (!DECIMAL_RE.test(norm) || Number(norm) <= 0) {
      return "Belge tutarı sıfırdan büyük geçerli bir ondalık sayı olmalıdır (ör. 12500.00).";
    }
    return null;
  }

  function handleUploadSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canManageDocuments || actionInFlightRef.current || uploadMutation.isPending) return;
    if (!selectedFile) {
      setUploadFormError("Lütfen yüklenecek bir PDF, PNG veya JPEG dosyası seçin.");
      return;
    }
    const amountErr = validateOptionalPositiveDecimal(uploadAmount);
    if (amountErr) {
      setUploadFormError(amountErr);
      return;
    }
    setUploadFormError(null);
    actionInFlightRef.current = true;
    uploadMutation.mutate();
  }

  function openEditMetadata(doc: DocumentRead) {
    setEditingDoc(doc);
    setEditDocType(doc.doc_type);
    setEditDocNumber(doc.document_number ?? "");
    setEditTaxId(doc.vendor_tax_id_declared ?? "");
    setEditAmount(doc.document_amount ?? "");
    setEditCurrency(doc.document_currency ?? "");
    setEditDocDate(doc.document_date ?? "");
    setEditValidUntil(doc.valid_until ?? "");
    setEditFormError(null);
  }

  function handleMetadataSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canManageDocuments || !editingDoc || actionInFlightRef.current || metadataMutation.isPending) {
      return;
    }
    const amountErr = validateOptionalPositiveDecimal(editAmount);
    if (amountErr) {
      setEditFormError(amountErr);
      return;
    }
    setEditFormError(null);
    actionInFlightRef.current = true;
    metadataMutation.mutate();
  }

  function handleRequestDeactivateConfirm(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = deactivateReason.trim();
    if (trimmed.length < 5) {
      setDeactivateReasonErr("Pasifleştirme gerekçesi en az 5 karakter olmalıdır.");
      return;
    }
    if (trimmed.length > 300) {
      setDeactivateReasonErr("Pasifleştirme gerekçesi en fazla 300 karakter olabilir.");
      return;
    }
    setDeactivateReasonErr(null);
    setConfirmDeactivateOpen(true);
  }

  function handleConfirmDeactivate() {
    if (!deactivateTarget || actionInFlightRef.current || deactivateMutation.isPending) return;
    actionInFlightRef.current = true;
    deactivateMutation.mutate({
      docId: deactivateTarget.id,
      reason: deactivateReason.trim(),
    });
  }

  async function handleDownload(doc: DocumentRead) {
    if (isSystemAdmin || downloadingDocId !== null) return;
    setDownloadingDocId(doc.id);
    setDownloadError(null);
    try {
      const result = await downloadDocumentBlob(doc.id, doc.original_filename_sanitized);
      triggerBrowserBlobDownload(result.blob, result.filename);
      pushToast("info", `"${result.filename}" indirildi.`);
    } catch (err) {
      setDownloadError(err);
    } finally {
      setDownloadingDocId(null);
    }
  }

  const docs = documentsQuery.data ?? [];
  const activeCount = docs.filter((d) => d.is_active).length;

  return (
    <section
      aria-label="Satın alma belgeleri"
      className="rounded-lg border border-slate-200 bg-white p-5 space-y-4"
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2">
            <Paperclip className="h-4 w-4 text-blue-800" aria-hidden="true" />
            <h3 className="text-base font-semibold text-slate-900">
              Satın Alma Belgeleri ({activeCount} aktif / {docs.length} toplam)
            </h3>
          </div>
          <p className="mt-0.5 text-xs text-slate-600">
            PDF, PNG veya JPEG belgeleri (maks. 10 MiB, talep başına en fazla 10 aktif belge).
            İçerik ve güvenlik doğrulaması sunucu tarafından yapılır.
          </p>
        </div>

        {canManageDocuments && !isSystemAdmin ? (
          <button
            type="button"
            onClick={() => setShowUploadForm((prev) => !prev)}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
          >
            <Upload className="h-4 w-4" aria-hidden="true" />
            {showUploadForm ? "Yükleme Formunu Kapat" : "Belge Yükle"}
          </button>
        ) : null}
      </div>

      {isSystemAdmin ? (
        <p className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
          Sistem yöneticisi ticari belgeleri indiremez veya değiştiremez (en az yetki ilkesi).
        </p>
      ) : null}

      {uploadMutation.isError ? (
        <ErrorAlert error={uploadMutation.error} title="Belge yüklenemedi" />
      ) : null}
      {metadataMutation.isError ? (
        <ErrorAlert error={metadataMutation.error} title="Belge üst verileri güncellenemedi" />
      ) : null}
      {deactivateMutation.isError ? (
        <ErrorAlert error={deactivateMutation.error} title="Belge pasifleştirilemedi" />
      ) : null}
      {downloadError ? (
        <ErrorAlert error={downloadError} title="Belge indirilemedi" />
      ) : null}

      {/* Upload Form (FormData) */}
      {canManageDocuments && !isSystemAdmin && showUploadForm ? (
        <form
          onSubmit={handleUploadSubmit}
          className="space-y-4 rounded-lg border border-blue-200 bg-blue-50/30 p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">
            Yeni Belge Yükle (Talep Sürümü: v{requestVersion})
          </h4>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <div className="sm:col-span-2">
              <label
                htmlFor="doc-upload-file"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Dosya Seçin (PDF, PNG, JPG/JPEG · Maks. 10 MiB) <span className="text-rose-600">*</span>
              </label>
              <input
                ref={fileInputRef}
                id="doc-upload-file"
                type="file"
                accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg"
                onChange={(e) => handleFileChange(e.target.files?.[0] ?? null)}
                className="block min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-xs text-slate-800 file:mr-3 file:rounded file:border-0 file:bg-blue-50 file:px-2.5 file:py-1 file:text-xs file:font-semibold file:text-blue-900"
              />
              {fileClientWarning ? (
                <p
                  role="status"
                  className="mt-1 flex items-center gap-1 text-xs font-medium text-amber-800"
                >
                  <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  {fileClientWarning}
                </p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor="doc-upload-type"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Türü <span className="text-rose-600">*</span>
              </label>
              <select
                id="doc-upload-type"
                value={uploadDocType}
                onChange={(e) => setUploadDocType(e.target.value as DocumentType)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                {DOC_TYPE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label
                htmlFor="doc-upload-number"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge / Fatura No
              </label>
              <input
                id="doc-upload-number"
                type="text"
                maxLength={64}
                value={uploadDocNumber}
                onChange={(e) => setUploadDocNumber(e.target.value)}
                placeholder="Örn. INV-2026-0042"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>

            <div>
              <label
                htmlFor="doc-upload-tax-id"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Beyan Edilen Tedarikçi VKN
              </label>
              <input
                id="doc-upload-tax-id"
                type="text"
                maxLength={32}
                value={uploadTaxId}
                onChange={(e) => setUploadTaxId(e.target.value)}
                placeholder="10 haneli VKN"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>

            <div>
              <label
                htmlFor="doc-upload-amount"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Tutarı (Opsiyonel)
              </label>
              <input
                id="doc-upload-amount"
                type="text"
                inputMode="decimal"
                value={uploadAmount}
                onChange={(e) => setUploadAmount(e.target.value)}
                placeholder="Örn. 48000.00"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>

            <div>
              <label
                htmlFor="doc-upload-currency"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Para Birimi
              </label>
              <select
                id="doc-upload-currency"
                value={uploadCurrency}
                onChange={(e) => setUploadCurrency(e.target.value as CurrencyCode | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">Belirtilmedi</option>
                <option value="TRY">TRY</option>
                <option value="USD">USD</option>
                <option value="EUR">EUR</option>
              </select>
            </div>

            <div>
              <label
                htmlFor="doc-upload-date"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Tarihi
              </label>
              <input
                id="doc-upload-date"
                type="date"
                value={uploadDocDate}
                onChange={(e) => setUploadDocDate(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>

            <div>
              <label
                htmlFor="doc-upload-valid-until"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Geçerlilik Tarihi
              </label>
              <input
                id="doc-upload-valid-until"
                type="date"
                value={uploadValidUntil}
                onChange={(e) => setUploadValidUntil(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>

          {uploadFormError ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {uploadFormError}
            </p>
          ) : null}

          <div className="flex flex-col gap-2 sm:flex-row sm:justify-end">
            <button
              type="button"
              disabled={uploadMutation.isPending}
              onClick={() => setShowUploadForm(false)}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={uploadMutation.isPending}
              className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              <Upload className="h-4 w-4" aria-hidden="true" />
              {uploadMutation.isPending ? "Yükleniyor..." : "Belgeyi Yükle"}
            </button>
          </div>
        </form>
      ) : null}

      {/* Metadata Edit Panel */}
      {canManageDocuments && !isSystemAdmin && editingDoc ? (
        <form
          onSubmit={handleMetadataSubmit}
          className="space-y-3 rounded-lg border border-blue-200 bg-slate-50 p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">
            Belge Üst Verilerini Düzenle: {editingDoc.original_filename_sanitized} (v{requestVersion})
          </h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <div>
              <label
                htmlFor="doc-edit-type"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Türü
              </label>
              <select
                id="doc-edit-type"
                value={editDocType}
                onChange={(e) => setEditDocType(e.target.value as DocumentType)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                {DOC_TYPE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label
                htmlFor="doc-edit-number"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge / Fatura No
              </label>
              <input
                id="doc-edit-number"
                type="text"
                maxLength={64}
                value={editDocNumber}
                onChange={(e) => setEditDocNumber(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label
                htmlFor="doc-edit-tax-id"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Tedarikçi VKN
              </label>
              <input
                id="doc-edit-tax-id"
                type="text"
                maxLength={32}
                value={editTaxId}
                onChange={(e) => setEditTaxId(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label
                htmlFor="doc-edit-amount"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Tutarı
              </label>
              <input
                id="doc-edit-amount"
                type="text"
                inputMode="decimal"
                value={editAmount}
                onChange={(e) => setEditAmount(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>
            <div>
              <label
                htmlFor="doc-edit-currency"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Para Birimi
              </label>
              <select
                id="doc-edit-currency"
                value={editCurrency}
                onChange={(e) => setEditCurrency(e.target.value as CurrencyCode | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">Belirtilmedi</option>
                <option value="TRY">TRY</option>
                <option value="USD">USD</option>
                <option value="EUR">EUR</option>
              </select>
            </div>
            <div>
              <label
                htmlFor="doc-edit-date"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Belge Tarihi
              </label>
              <input
                id="doc-edit-date"
                type="date"
                value={editDocDate}
                onChange={(e) => setEditDocDate(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label
                htmlFor="doc-edit-valid-until"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Geçerlilik Tarihi
              </label>
              <input
                id="doc-edit-valid-until"
                type="date"
                value={editValidUntil}
                onChange={(e) => setEditValidUntil(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>

          {editFormError ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {editFormError}
            </p>
          ) : null}

          <div className="flex flex-col gap-2 sm:flex-row sm:justify-end">
            <button
              type="button"
              disabled={metadataMutation.isPending}
              onClick={() => setEditingDoc(null)}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={metadataMutation.isPending}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              {metadataMutation.isPending ? "Kaydediliyor..." : "Üst Veriyi Kaydet"}
            </button>
          </div>
        </form>
      ) : null}

      {/* Deactivate Reason Panel */}
      {canManageDocuments && !isSystemAdmin && deactivateTarget ? (
        <form
          onSubmit={handleRequestDeactivateConfirm}
          className="space-y-3 rounded-lg border border-rose-200 bg-rose-50/50 p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-rose-950">
            Belgeyi Pasifleştir: {deactivateTarget.original_filename_sanitized}
          </h4>
          <div>
            <label
              htmlFor="doc-deactivate-reason"
              className="mb-1 block text-xs font-medium text-rose-950"
            >
              Pasifleştirme Gerekçesi (En az 5 karakter) <span className="text-rose-600">*</span>
            </label>
            <textarea
              id="doc-deactivate-reason"
              rows={2}
              value={deactivateReason}
              onChange={(e) => {
                setDeactivateReason(e.target.value);
                if (deactivateReasonErr) setDeactivateReasonErr(null);
              }}
              placeholder="Örn. Hatalı teklif belgesi yüklendi, güncel belge eklenecek."
              className="w-full rounded-md border border-rose-300 bg-white px-3 py-2 text-sm text-slate-900"
            />
            {deactivateReasonErr ? (
              <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                {deactivateReasonErr}
              </p>
            ) : null}
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:justify-end">
            <button
              type="button"
              disabled={deactivateMutation.isPending}
              onClick={() => {
                setDeactivateTarget(null);
                setDeactivateReason("");
                setDeactivateReasonErr(null);
              }}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={deactivateMutation.isPending}
              className="inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800 disabled:opacity-50"
            >
              <Ban className="h-4 w-4" aria-hidden="true" />
              Pasifleştirmeyi Onayla
            </button>
          </div>
        </form>
      ) : null}

      {/* Documents List */}
      {documentsQuery.isLoading ? (
        <LoadingSkeleton rows={3} label="Belgeler yükleniyor..." />
      ) : documentsQuery.isError ? (
        <ErrorAlert
          error={documentsQuery.error}
          title="Satın alma belgeleri alınamadı"
          onRetry={() => void documentsQuery.refetch()}
        />
      ) : docs.length === 0 ? (
        <EmptyState
          title="Bu talebe henüz belge eklenmemiş"
          description="Teklif, fatura, teknik şartname veya sözleşme belgeleri eklendiğinde burada listelenecektir."
          icon={<FileText className="h-5 w-5" aria-hidden="true" />}
        />
      ) : (
        <ul className="space-y-2.5">
          {docs.map((doc) => (
            <li
              key={doc.id}
              className={`rounded-lg border p-3.5 text-sm ${
                doc.is_active
                  ? "border-slate-200 bg-slate-50/60"
                  : "border-slate-200 bg-slate-100/70 opacity-80"
              }`}
            >
              <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate font-semibold text-slate-900">
                      {doc.original_filename_sanitized}
                    </span>
                    <StatusBadge
                      label={doc.is_active ? "Aktif" : "Pasif"}
                      tone={doc.is_active ? "success" : "neutral"}
                    />
                    <StatusBadge
                      label={DOCUMENT_TYPE_LABEL[doc.doc_type] ?? doc.doc_type}
                      tone="info"
                    />
                    <span className="rounded bg-white px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-200">
                      {DOCUMENT_METADATA_SOURCE_LABEL[doc.metadata_source] ?? doc.metadata_source}
                    </span>
                  </div>

                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600 tabular-nums">
                    <span>{doc.mime_type_verified}</span>
                    <span>{formatFileSizeTr(doc.size_bytes)}</span>
                    {doc.page_count !== null ? <span>{doc.page_count} sayfa</span> : null}
                    {doc.image_width && doc.image_height ? (
                      <span>
                        {doc.image_width}×{doc.image_height}px
                      </span>
                    ) : null}
                    <span>Yükleme: {formatDateTimeTr(doc.uploaded_at)}</span>
                  </div>

                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-700">
                    {doc.document_number ? (
                      <span>
                        Belge No: <strong className="font-mono">{doc.document_number}</strong>
                      </span>
                    ) : null}
                    {doc.vendor_tax_id_declared ? (
                      <span>
                        VKN: <strong className="font-mono">{doc.vendor_tax_id_declared}</strong>
                      </span>
                    ) : null}
                    {doc.document_amount ? (
                      <span className="tabular-nums">
                        Tutar:{" "}
                        <strong>
                          {formatMoneyTr(doc.document_amount, doc.document_currency ?? "TRY")}
                        </strong>
                      </span>
                    ) : null}
                    {doc.document_date ? (
                      <span>Tarih: {formatDateTr(doc.document_date)}</span>
                    ) : null}
                    {doc.valid_until ? (
                      <span>Geçerlilik: {formatDateTr(doc.valid_until)}</span>
                    ) : null}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  {!isSystemAdmin ? (
                    <button
                      type="button"
                      disabled={downloadingDocId !== null}
                      onClick={() => void handleDownload(doc)}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                    >
                      <Download className="h-3.5 w-3.5" aria-hidden="true" />
                      {downloadingDocId === doc.id ? "İndiriliyor..." : "İndir"}
                    </button>
                  ) : null}

                  {canManageDocuments && !isSystemAdmin && doc.is_active ? (
                    <>
                      <button
                        type="button"
                        onClick={() => openEditMetadata(doc)}
                        className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100"
                      >
                        <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                        Üst Veri Düzenle
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setDeactivateTarget(doc);
                          setDeactivateReason("");
                          setDeactivateReasonErr(null);
                        }}
                        className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-800 hover:bg-rose-100"
                      >
                        <Ban className="h-3.5 w-3.5" aria-hidden="true" />
                        Pasifleştir
                      </button>
                    </>
                  ) : null}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}

      <ConfirmDialog
        open={confirmDeactivateOpen && deactivateTarget !== null}
        title="Belgeyi pasifleştiriyorsunuz"
        description="Pasifleştirilen belge kural değerlendirmelerinde aktif sayılmaz ve üst verileri tekrar düzenlenemez. Talep sürümü artırılacaktır."
        details={
          deactivateTarget ? (
            <dl className="space-y-1.5">
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Belge:</dt>
                <dd className="font-semibold text-slate-900">
                  {deactivateTarget.original_filename_sanitized}
                </dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Beklenen Talep Sürümü:</dt>
                <dd className="font-mono text-slate-900">v{requestVersion}</dd>
              </div>
              <div className="border-t border-slate-200 pt-1.5">
                <dt className="text-slate-500">Gerekçe:</dt>
                <dd className="mt-0.5 text-slate-800">{deactivateReason.trim()}</dd>
              </div>
            </dl>
          ) : null
        }
        confirmLabel="Belgeyi Pasifleştir"
        tone="danger"
        busy={deactivateMutation.isPending}
        onConfirm={handleConfirmDeactivate}
        onCancel={() => {
          if (!deactivateMutation.isPending) setConfirmDeactivateOpen(false);
        }}
      />
    </section>
  );
}
