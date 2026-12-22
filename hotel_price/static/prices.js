/* 用十进制整数精确计算，最后分别四舍五入，避免中间舍入和浮点尾差。 */
function formatHotelPrice(raw) {
  const text = String(raw ?? '').trim();
  const match = /^[￥¥]?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:元)?$/.exec(text);
  if (!match) return text;
  const [whole, fraction = ''] = match[1].replaceAll(',', '').split('.');
  const amount = BigInt(whole + fraction);
  const scale = fraction.length;
  function integer(value, places) {
    const divisor = 10n ** BigInt(places);
    return ((value + divisor / 2n) / divisor).toString();
  }
  return [integer(amount, scale), integer(amount * 85n, scale + 2),
    integer(amount * 85n * 92n, scale + 4)].join('/');
}

if (typeof module !== 'undefined') module.exports = {formatHotelPrice};
