/* Hidden phone numbers. A number a logged call marked do-not-call or invalid reaches
 * non-admins masked ("••••••3210") — the server does it in every response
 * (app/services/phone_mask_service.py). The UI shows the mask as plain text (never a
 * tel: / wa.me link) and may send it back: the server resolves it from the job. */
const MASK_CHAR = "•";

export const HIDDEN_PHONE_TITLE =
  "Number hidden — a logged call marked it do-not-call or invalid. An admin can remove the flag.";

/** True for a masked number. */
export const isMaskedPhone = (v) => typeof v === "string" && v.includes(MASK_CHAR);

/** Same mask as the server's mask_phone_number; used right after a call flags a number,
 * before the rows are re-fetched. An already masked value is returned as is. */
export function maskPhone(v) {
  if (!v || isMaskedPhone(v)) return v;
  const digits = String(v).replace(/\D/g, "").slice(-10);
  return MASK_CHAR.repeat(6) + digits.slice(digits.length >= 8 ? -4 : -2);
}

/** wa.me link for a number; null when it is missing or hidden. */
export const whatsAppHref = (v) =>
  (v && !isMaskedPhone(v) ? `https://wa.me/${v.replace(/\D/g, "")}` : null);
