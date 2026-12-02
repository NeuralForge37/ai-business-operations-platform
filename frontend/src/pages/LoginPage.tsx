/**
 * Corporate Turkish login page wired to real POST /api/v1/auth/login + GET /api/v1/auth/me.
 * Strictly zero demo account shortcuts or fake login fallbacks.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { Building2, Eye, EyeOff, Lock } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { useNavigate } from "react-router-dom";
import { z } from "zod";
import { ErrorAlert } from "../components/ui/Feedback";
import { useAuth } from "../context/AuthContext";

const loginSchema = z.object({
  email: z
    .string()
    .trim()
    .min(1, "E-posta adresi zorunludur.")
    .email("Geçerli bir kurumsal e-posta adresi girin."),
  password: z
    .string()
    .min(1, "Parola zorunludur.")
    .max(256, "Parola en fazla 256 karakter olabilir."),
});

type LoginFormValues = z.infer<typeof loginSchema>;

export function LoginPage() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [showPassword, setShowPassword] = useState(false);
  const [submitError, setSubmitError] = useState<unknown>(null);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<LoginFormValues>({
    resolver: zodResolver(loginSchema),
    defaultValues: { email: "", password: "" },
  });

  async function onSubmit(values: LoginFormValues) {
    setSubmitError(null);
    try {
      // Send raw password unmodified per backend LoginRequest contract
      await login({ email: values.email.trim(), password: values.password });
      navigate("/", { replace: true });
    } catch (err) {
      setSubmitError(err);
    }
  }

  return (
    <div className="flex min-h-screen w-full flex-col justify-center bg-slate-50 px-4 py-8 sm:px-6">
      <div className="mx-auto w-full max-w-md">
        <div className="mb-6 flex flex-col items-center text-center">
          <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-lg bg-blue-800 text-white shadow-xs">
            <Building2 className="h-6 w-6" aria-hidden="true" />
          </div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-900">
            AI Business Operations Platform
          </h1>
          <p className="mt-1 text-sm text-slate-600">
            Kurumsal hesabınızla güvenli oturum açın
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs sm:p-7">
          {submitError ? (
            <div className="mb-4">
              <ErrorAlert error={submitError} title="Giriş başarısız" />
            </div>
          ) : null}

          <form
            onSubmit={handleSubmit(onSubmit)}
            noValidate
            className="space-y-4"
            aria-label="Giriş formu"
          >
            <div>
              <label
                htmlFor="login-email"
                className="mb-1.5 block text-sm font-medium text-slate-800"
              >
                Kurumsal E-posta
              </label>
              <input
                id="login-email"
                type="email"
                autoComplete="username"
                inputMode="email"
                aria-invalid={Boolean(errors.email)}
                aria-describedby={errors.email ? "login-email-error" : undefined}
                placeholder="ad.soyad@sirket.com"
                {...register("email")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3.5 py-2.5 text-base text-slate-900 placeholder:text-slate-400 focus:border-blue-700 focus:ring-2 focus:ring-blue-700/20 focus:outline-none sm:text-sm"
              />
              {errors.email ? (
                <p
                  id="login-email-error"
                  role="alert"
                  className="mt-1 text-xs font-medium text-rose-700"
                >
                  {errors.email.message}
                </p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor="login-password"
                className="mb-1.5 block text-sm font-medium text-slate-800"
              >
                Parola
              </label>
              <div className="relative">
                <input
                  id="login-password"
                  type={showPassword ? "text" : "password"}
                  autoComplete="current-password"
                  aria-invalid={Boolean(errors.password)}
                  aria-describedby={
                    errors.password ? "login-password-error" : undefined
                  }
                  placeholder="••••••••••••"
                  {...register("password")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white py-2.5 pr-12 pl-3.5 text-base text-slate-900 placeholder:text-slate-400 focus:border-blue-700 focus:ring-2 focus:ring-blue-700/20 focus:outline-none sm:text-sm"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((prev) => !prev)}
                  aria-label={showPassword ? "Parolayı gizle" : "Parolayı göster"}
                  className="absolute top-1/2 right-1 flex min-h-[40px] min-w-[40px] -translate-y-1/2 items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 hover:text-slate-800"
                >
                  {showPassword ? (
                    <EyeOff className="h-4 w-4" aria-hidden="true" />
                  ) : (
                    <Eye className="h-4 w-4" aria-hidden="true" />
                  )}
                </button>
              </div>
              {errors.password ? (
                <p
                  id="login-password-error"
                  role="alert"
                  className="mt-1 text-xs font-medium text-rose-700"
                >
                  {errors.password.message}
                </p>
              ) : null}
            </div>

            <button
              type="submit"
              disabled={isSubmitting}
              className="mt-2 flex min-h-[44px] w-full items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2.5 text-sm font-semibold text-white hover:bg-blue-900 focus:ring-2 focus:ring-blue-700/40 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
            >
              <Lock className="h-4 w-4" aria-hidden="true" />
              {isSubmitting ? "Giriş yapılıyor..." : "Giriş Yap"}
            </button>
          </form>
        </div>

        <p className="mt-5 text-center text-xs text-slate-500">
          Oturum belirteçleri tarayıcı depolama alanına yazılmaz; tüm yetkiler sunucu
          tarafında doğrulanır.
        </p>
      </div>
    </div>
  );
}
