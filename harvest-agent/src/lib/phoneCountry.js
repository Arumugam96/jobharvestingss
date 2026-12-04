// Country of a phone number from its international dialing code — display only
// (My Workspace's Mobile cell). Only numbers written in international form
// ("+91 …" / "0091 …") resolve; a bare local number returns null rather than
// being guessed from the job's location.

const DIAL_CODES = {
  1: "US/Canada", 7: "Russia/Kazakhstan", 20: "Egypt", 27: "South Africa", 30: "Greece",
  31: "Netherlands", 32: "Belgium", 33: "France", 34: "Spain", 36: "Hungary", 39: "Italy",
  40: "Romania", 41: "Switzerland", 43: "Austria", 44: "UK", 45: "Denmark", 46: "Sweden",
  47: "Norway", 48: "Poland", 49: "Germany", 51: "Peru", 52: "Mexico", 54: "Argentina",
  55: "Brazil", 56: "Chile", 57: "Colombia", 60: "Malaysia", 61: "Australia", 62: "Indonesia",
  63: "Philippines", 64: "New Zealand", 65: "Singapore", 66: "Thailand", 81: "Japan",
  82: "South Korea", 84: "Vietnam", 86: "China", 90: "Turkey", 91: "India", 92: "Pakistan",
  93: "Afghanistan", 94: "Sri Lanka", 95: "Myanmar", 98: "Iran", 212: "Morocco", 216: "Tunisia",
  234: "Nigeria", 254: "Kenya", 351: "Portugal", 352: "Luxembourg", 353: "Ireland",
  354: "Iceland", 356: "Malta", 357: "Cyprus", 358: "Finland", 359: "Bulgaria", 370: "Lithuania",
  371: "Latvia", 372: "Estonia", 380: "Ukraine", 385: "Croatia", 386: "Slovenia",
  420: "Czechia", 421: "Slovakia", 852: "Hong Kong", 853: "Macau", 855: "Cambodia",
  880: "Bangladesh", 886: "Taiwan", 960: "Maldives", 961: "Lebanon", 962: "Jordan",
  965: "Kuwait", 966: "Saudi Arabia", 968: "Oman", 971: "UAE", 972: "Israel", 973: "Bahrain",
  974: "Qatar", 977: "Nepal",
};

/**
 * "+91 98…" → { country: "India", code: "+91" }; null when the number has no
 * international prefix or an unknown code.
 * @param {string} phone
 */
export function phoneCountry(phone) {
  const s = String(phone || "").trim();
  let digits;
  if (s.startsWith("+")) digits = s.slice(1).replace(/\D/g, "");
  else if (s.startsWith("00")) digits = s.slice(2).replace(/\D/g, "");
  else return null;
  // Dialing codes are prefix-free, so the first 1–3-digit match is the code.
  for (let len = 1; len <= 3 && len < digits.length; len++) {
    const code = digits.slice(0, len);
    if (DIAL_CODES[code]) return { country: DIAL_CODES[code], code: "+" + code };
  }
  return null;
}
