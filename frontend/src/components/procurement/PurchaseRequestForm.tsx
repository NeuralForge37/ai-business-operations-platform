/**
 * Reusable strict Purchase Request form for creating (POST /requests) and editing
 * (PATCH /requests/{id}) multi-item purchase requests.
 *
 * Security & Precision invariants:
 * - All financial fields (declared_amount, quantity, unit_price, tax_rate) are validated
 *   and submitted strictly as Decimal strings (NEVER JS floats).
 * - Uses real GET /vendors reference list when available; never fabricates vendors.
 * - Strictly separates DRAFT save from submission (submit is a separate action).
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { AlertCircle, Plus, Trash2 } from "lucide-react";
import { useFieldArray, useForm } from "react-hook-form";
import { z } from "zod";
import { VENDOR_STATUS_LABEL } from "../../lib/formatters";
import type {
  CurrencyCode,
  PurchaseRequestCreatePayload,
  PurchaseRequestRead,
  VendorRead,
} from "../../types/api";

const DECIMAL_RE = /^\d+(?:[.,]\d{1,6})?$/;

export function normalizeDecimalInput(raw: string): string {
  return raw.trim().replace(",", ".");
}

function isPositiveDecimal(raw: string): boolean {
  const norm = normalizeDecimalInput(raw);
  if (!DECIMAL_RE.test(norm)) return false;
  return Number(norm) > 0;
}

function isNonNegativeDecimal(raw: string): boolean {
  const norm = normalizeDecimalInput(raw);
  if (!DECIMAL_RE.test(norm)) return false;
  return Number(norm) >= 0;
}

function isTaxRateDecimal(raw: string): boolean {
  const norm = normalizeDecimalInput(raw);
  if (!DECIMAL_RE.test(norm)) return false;
  const val = Number(norm);
  return val >= 0 && val <= 1;
}

const lineItemSchema = z.object({
  description: z
    .string()
    .trim()
    .min(2, "Kalem açıklaması en az 2 karakter olmalıdır.")
    .max(255, "Kalem açıklaması en fazla 255 karakter olabilir."),
  quantity: z
    .string()
    .trim()
    .refine(isPositiveDecimal, "Miktar sıfırdan büyük geçerli bir ondalık sayı olmalıdır."),
  unit: z
    .string()
    .trim()
    .min(1, "Birim zorunludur.")
    .max(32, "Birim en fazla 32 karakter olabilir."),
  unit_price: z
    .string()
    .trim()
    .refine(isNonNegativeDecimal, "Birim fiyat 0 veya daha büyük geçerli bir sayı olmalıdır."),
  tax_rate: z
    .string()
    .trim()
    .refine(isTaxRateDecimal, "Vergi oranı 0 ile 1 arasında olmalıdır (ör. 0.20)."),
});

const purchaseRequestFormSchema = z.object({
  title: z
    .string()
    .trim()
    .min(3, "Talep başlığı en az 3 karakter olmalıdır.")
    .max(200, "Talep başlığı en fazla 200 karakter olabilir."),
  description: z
    .string()
    .trim()
    .min(5, "Talep açıklaması en az 5 karakter olmalıdır.")
    .max(4000, "Talep açıklaması en fazla 4000 karakter olabilir."),
  category: z
    .string()
    .trim()
    .min(2, "Kategori en az 2 karakter olmalıdır.")
    .max(64, "Kategori en fazla 64 karakter olabilir."),
  currency: z.enum(["TRY", "USD", "EUR"]),
  declared_amount: z
    .string()
    .trim()
    .refine(isPositiveDecimal, "Beyan edilen tutar sıfırdan büyük geçerli bir sayı olmalıdır."),
  vendor_id: z.string().trim(),
  vendor_name_input: z
    .string()
    .trim()
    .max(160, "Tedarikçi adı en fazla 160 karakter olabilir.")
    .refine(
      (val) => val.length === 0 || val.length >= 2,
      "Serbest tedarikçi adı giriliyorsa en az 2 karakter olmalıdır."
    ),
  fiscal_year: z.coerce
    .number()
    .int("Mali yıl tam sayı olmalıdır.")
    .min(2020, "Mali yıl en az 2020 olmalıdır.")
    .max(2100, "Mali yıl en fazla 2100 olabilir."),
  fiscal_quarter: z.coerce
    .number()
    .int("Çeyrek tam sayı olmalıdır.")
    .min(1, "Çeyrek 1 ile 4 arasında olmalıdır.")
    .max(4, "Çeyrek 1 ile 4 arasında olmalıdır."),
  needed_by_date: z.string().trim(),
  items: z
    .array(lineItemSchema)
    .min(1, "En az bir satın alma kalemi eklenmelidir.")
    .max(100, "En fazla 100 kalem eklenebilir."),
});

type PurchaseRequestFormValues = z.infer<typeof purchaseRequestFormSchema>;

export interface PurchaseRequestFormProps {
  mode: "create" | "edit";
  initialRequest?: PurchaseRequestRead;
  vendors: VendorRead[];
  vendorsLoading?: boolean;
  submitting: boolean;
  submitLabel: string;
  onSubmitPayload: (payload: PurchaseRequestCreatePayload) => void;
  onCancel?: () => void;
}

function getDefaultFiscalYearAndQuarter(): { year: number; quarter: number } {
  const now = new Date();
  const year = now.getFullYear();
  const quarter = Math.floor(now.getMonth() / 3) + 1;
  return { year, quarter };
}

export function PurchaseRequestForm({
  mode,
  initialRequest,
  vendors,
  vendorsLoading = false,
  submitting,
  submitLabel,
  onSubmitPayload,
  onCancel,
}: PurchaseRequestFormProps) {
  const defaults = getDefaultFiscalYearAndQuarter();

  const form = useForm<PurchaseRequestFormValues>({
    resolver: zodResolver(purchaseRequestFormSchema),
    defaultValues: initialRequest
      ? {
          title: initialRequest.title,
          description: initialRequest.description,
          category: initialRequest.category,
          currency: initialRequest.currency as CurrencyCode,
          declared_amount: String(initialRequest.declared_amount),
          vendor_id: initialRequest.vendor_id ?? "",
          vendor_name_input: initialRequest.vendor_name_input ?? "",
          fiscal_year: initialRequest.fiscal_year,
          fiscal_quarter: initialRequest.fiscal_quarter,
          needed_by_date: initialRequest.needed_by_date ?? "",
          items:
            initialRequest.items.length > 0
              ? initialRequest.items.map((item) => ({
                  description: item.description,
                  quantity: String(item.quantity),
                  unit: item.unit,
                  unit_price: String(item.unit_price),
                  tax_rate: String(item.tax_rate),
                }))
              : [
                  {
                    description: "",
                    quantity: "1",
                    unit: "adet",
                    unit_price: "",
                    tax_rate: "0.20",
                  },
                ],
        }
      : {
          title: "",
          description: "",
          category: "IT_HARDWARE",
          currency: "TRY",
          declared_amount: "",
          vendor_id: "",
          vendor_name_input: "",
          fiscal_year: defaults.year,
          fiscal_quarter: defaults.quarter,
          needed_by_date: "",
          items: [
            {
              description: "",
              quantity: "1",
              unit: "adet",
              unit_price: "",
              tax_rate: "0.20",
            },
          ],
        },
  });

  const { fields, append, remove } = useFieldArray({
    control: form.control,
    name: "items",
  });

  function handleValidSubmit(values: PurchaseRequestFormValues) {
    const payload: PurchaseRequestCreatePayload = {
      title: values.title.trim(),
      description: values.description.trim(),
      category: values.category.trim().toUpperCase(),
      currency: values.currency,
      declared_amount: normalizeDecimalInput(values.declared_amount),
      vendor_id: values.vendor_id ? values.vendor_id : null,
      vendor_name_input: values.vendor_name_input.trim()
        ? values.vendor_name_input.trim()
        : null,
      fiscal_year: values.fiscal_year,
      fiscal_quarter: values.fiscal_quarter,
      needed_by_date: values.needed_by_date ? values.needed_by_date : null,
      items: values.items.map((item) => ({
        description: item.description.trim(),
        quantity: normalizeDecimalInput(item.quantity),
        unit: item.unit.trim(),
        unit_price: normalizeDecimalInput(item.unit_price),
        tax_rate: normalizeDecimalInput(item.tax_rate),
      })),
    };
    onSubmitPayload(payload);
  }

  return (
    <form
      onSubmit={(e) => void form.handleSubmit(handleValidSubmit)(e)}
      className="space-y-5"
      noValidate
    >
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <div className="sm:col-span-2">
          <label
            htmlFor={`pr-title-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Talep Başlığı <span className="text-rose-600">*</span>
          </label>
          <input
            id={`pr-title-${mode}`}
            type="text"
            {...form.register("title")}
            placeholder="Örn. Üretim sunucusu yenileme alımı"
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.title ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.title.message}
            </p>
          ) : null}
        </div>

        <div>
          <label
            htmlFor={`pr-category-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Kategori <span className="text-rose-600">*</span>
          </label>
          <input
            id={`pr-category-${mode}`}
            type="text"
            {...form.register("category")}
            placeholder="Örn. IT_HARDWARE, SOFTWARE, OFFICE"
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 uppercase focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.category ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.category.message}
            </p>
          ) : null}
        </div>

        <div className="sm:col-span-2 lg:col-span-3">
          <label
            htmlFor={`pr-description-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Talep Açıklaması ve Gerekçe <span className="text-rose-600">*</span>
          </label>
          <textarea
            id={`pr-description-${mode}`}
            rows={3}
            {...form.register("description")}
            placeholder="Alımın iş gerekçesini, teknik kapsamını ve teslimat beklentisini yazın..."
            className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.description ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.description.message}
            </p>
          ) : null}
        </div>

        <div>
          <label
            htmlFor={`pr-currency-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Para Birimi <span className="text-rose-600">*</span>
          </label>
          <select
            id={`pr-currency-${mode}`}
            {...form.register("currency")}
            className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          >
            <option value="TRY">TRY (Türk Lirası)</option>
            <option value="USD">USD (ABD Doları)</option>
            <option value="EUR">EUR (Euro)</option>
          </select>
        </div>

        <div>
          <label
            htmlFor={`pr-declared-amount-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Beyan Edilen Toplam Tutar <span className="text-rose-600">*</span>
          </label>
          <input
            id={`pr-declared-amount-${mode}`}
            type="text"
            inputMode="decimal"
            {...form.register("declared_amount")}
            placeholder="Örn. 12500.00"
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.declared_amount ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.declared_amount.message}
            </p>
          ) : null}
        </div>

        <div>
          <label
            htmlFor={`pr-needed-by-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            İhtiyaç Tarihi (Opsiyonel)
          </label>
          <input
            id={`pr-needed-by-${mode}`}
            type="date"
            {...form.register("needed_by_date")}
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          />
        </div>

        <div>
          <label
            htmlFor={`pr-fiscal-year-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Mali Yıl <span className="text-rose-600">*</span>
          </label>
          <input
            id={`pr-fiscal-year-${mode}`}
            type="number"
            min={2020}
            max={2100}
            {...form.register("fiscal_year")}
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.fiscal_year ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.fiscal_year.message}
            </p>
          ) : null}
        </div>

        <div>
          <label
            htmlFor={`pr-fiscal-quarter-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Mali Çeyrek <span className="text-rose-600">*</span>
          </label>
          <select
            id={`pr-fiscal-quarter-${mode}`}
            {...form.register("fiscal_quarter")}
            className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          >
            <option value={1}>Q1 (1. Çeyrek)</option>
            <option value={2}>Q2 (2. Çeyrek)</option>
            <option value={3}>Q3 (3. Çeyrek)</option>
            <option value={4}>Q4 (4. Çeyrek)</option>
          </select>
        </div>

        <div>
          <label
            htmlFor={`pr-vendor-id-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Kayıtlı Tedarikçi (Opsiyonel)
          </label>
          <select
            id={`pr-vendor-id-${mode}`}
            disabled={vendorsLoading}
            {...form.register("vendor_id")}
            className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 disabled:bg-slate-100 focus:border-blue-700 focus:outline-none"
          >
            <option value="">
              {vendorsLoading ? "Tedarikçiler yükleniyor..." : "Kayıtlı tedarikçi seçin..."}
            </option>
            {vendors.map((v) => (
              <option key={v.id} value={v.id}>
                {v.name} ({VENDOR_STATUS_LABEL[v.status] ?? v.status})
              </option>
            ))}
          </select>
        </div>

        <div className="sm:col-span-2 lg:col-span-3">
          <label
            htmlFor={`pr-vendor-name-${mode}`}
            className="mb-1 block text-xs font-medium text-slate-700"
          >
            Serbest Tedarikçi Adı (Opsiyonel)
          </label>
          <input
            id={`pr-vendor-name-${mode}`}
            type="text"
            {...form.register("vendor_name_input")}
            placeholder="Kayıtlı değilse tedarikçi ünvanını yazabilirsiniz"
            className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
          />
          {form.formState.errors.vendor_name_input ? (
            <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {form.formState.errors.vendor_name_input.message}
            </p>
          ) : null}
        </div>
      </div>

      {/* Multi-item line editor */}
      <div className="space-y-3 rounded-lg border border-slate-200 bg-slate-50/70 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h4 className="text-sm font-semibold text-slate-900">
              Satın Alma Kalemleri ({fields.length})
            </h4>
            <p className="text-xs text-slate-600">
              Alt toplam, vergi ve kur dönüşümü kayıt sırasında backend tarafından kesin Decimal
              aritmetiğiyle hesaplanır.
            </p>
          </div>
          <button
            type="button"
            disabled={submitting || fields.length >= 100}
            onClick={() =>
              append({
                description: "",
                quantity: "1",
                unit: "adet",
                unit_price: "",
                tax_rate: "0.20",
              })
            }
            className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-50"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            Kalem Ekle
          </button>
        </div>

        {form.formState.errors.items?.root ? (
          <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            {form.formState.errors.items.root.message}
          </p>
        ) : null}

        <div className="space-y-3">
          {fields.map((field, index) => {
            const itemErr = form.formState.errors.items?.[index];
            return (
              <div
                key={field.id}
                className="rounded-md border border-slate-200 bg-white p-3.5"
              >
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-semibold text-slate-700">
                    Kalem #{index + 1}
                  </span>
                  {fields.length > 1 ? (
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => remove(index)}
                      aria-label={`Kalem ${index + 1} kaldır`}
                      className="inline-flex min-h-[36px] items-center gap-1 rounded px-2 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                      Kaldır
                    </button>
                  ) : null}
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-6">
                  <div className="sm:col-span-2 lg:col-span-2">
                    <label
                      htmlFor={`pr-item-desc-${mode}-${index}`}
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Kalem Açıklaması <span className="text-rose-600">*</span>
                    </label>
                    <input
                      id={`pr-item-desc-${mode}-${index}`}
                      type="text"
                      {...form.register(`items.${index}.description`)}
                      placeholder="Ürün veya hizmet adı"
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
                    />
                    {itemErr?.description ? (
                      <p role="alert" className="mt-1 text-xs text-rose-700">
                        {itemErr.description.message}
                      </p>
                    ) : null}
                  </div>

                  <div>
                    <label
                      htmlFor={`pr-item-qty-${mode}-${index}`}
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Miktar <span className="text-rose-600">*</span>
                    </label>
                    <input
                      id={`pr-item-qty-${mode}-${index}`}
                      type="text"
                      inputMode="decimal"
                      {...form.register(`items.${index}.quantity`)}
                      placeholder="1"
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums focus:border-blue-700 focus:outline-none"
                    />
                    {itemErr?.quantity ? (
                      <p role="alert" className="mt-1 text-xs text-rose-700">
                        {itemErr.quantity.message}
                      </p>
                    ) : null}
                  </div>

                  <div>
                    <label
                      htmlFor={`pr-item-unit-${mode}-${index}`}
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Birim <span className="text-rose-600">*</span>
                    </label>
                    <input
                      id={`pr-item-unit-${mode}-${index}`}
                      type="text"
                      {...form.register(`items.${index}.unit`)}
                      placeholder="adet"
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
                    />
                    {itemErr?.unit ? (
                      <p role="alert" className="mt-1 text-xs text-rose-700">
                        {itemErr.unit.message}
                      </p>
                    ) : null}
                  </div>

                  <div>
                    <label
                      htmlFor={`pr-item-price-${mode}-${index}`}
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Birim Fiyat <span className="text-rose-600">*</span>
                    </label>
                    <input
                      id={`pr-item-price-${mode}-${index}`}
                      type="text"
                      inputMode="decimal"
                      {...form.register(`items.${index}.unit_price`)}
                      placeholder="1000.00"
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums focus:border-blue-700 focus:outline-none"
                    />
                    {itemErr?.unit_price ? (
                      <p role="alert" className="mt-1 text-xs text-rose-700">
                        {itemErr.unit_price.message}
                      </p>
                    ) : null}
                  </div>

                  <div>
                    <label
                      htmlFor={`pr-item-tax-${mode}-${index}`}
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Vergi Oranı (0–1) <span className="text-rose-600">*</span>
                    </label>
                    <input
                      id={`pr-item-tax-${mode}-${index}`}
                      type="text"
                      inputMode="decimal"
                      {...form.register(`items.${index}.tax_rate`)}
                      placeholder="0.20"
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums focus:border-blue-700 focus:outline-none"
                    />
                    {itemErr?.tax_rate ? (
                      <p role="alert" className="mt-1 text-xs text-rose-700">
                        {itemErr.tax_rate.message}
                      </p>
                    ) : null}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <div className="flex flex-col gap-2.5 sm:flex-row sm:justify-end">
        {onCancel ? (
          <button
            type="button"
            disabled={submitting}
            onClick={onCancel}
            className="inline-flex min-h-[44px] items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Vazgeç
          </button>
        ) : null}
        <button
          type="submit"
          disabled={submitting}
          className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-5 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
        >
          {submitting ? "Kaydediliyor..." : submitLabel}
        </button>
      </div>
    </form>
  );
}
