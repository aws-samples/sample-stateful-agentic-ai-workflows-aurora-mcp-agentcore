/** The day in the browser's time zone as YYYY-MM-DD, the form a date input takes. */
export function localToday(now = new Date()): string {
  const part = (value: number) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${part(now.getMonth() + 1)}-${part(now.getDate())}`;
}
