const ALLOWED_BROWSER_DOMAINS = [
  "chatgpt.com",
  "openai.com",
  "whatsapp.com",
  "spotify.com",
  "youtube.com",
  "youtu.be",
];

const SENSITIVE_ADULT_CONTENT =
  /(?<!\w)18\s*\+(?!\w)|\b(?:adult|nsfw|porn(?:ography|ographic)?|pornhub|xxx|onlyfans|erotic|nude|naked|hentai|xvideos|xnxx|xhamster|redtube|youporn|spankbang|rule34)\b|\bsex(?:ual)?\s+(?:content|video|videos|site|sites|images|pictures|chat)\b/i;

export function isSensitiveAdultContent(value: string): boolean {
  let decoded = value;
  try {
    decoded = decodeURIComponent(value);
  } catch {
    // Keep checking the original input when it contains malformed URL escapes.
  }
  return SENSITIVE_ADULT_CONTENT.test(decoded);
}

export function isAllowedBrowserUrl(value: string): boolean {
  try {
    const url = new URL(value);
    const host = url.hostname.toLowerCase().replace(/\.$/, "");
    return (
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      ALLOWED_BROWSER_DOMAINS.some(
        (domain) => host === domain || host.endsWith(`.${domain}`),
      )
    );
  } catch {
    return false;
  }
}
