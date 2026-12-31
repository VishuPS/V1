export async function showLookupResponse(url: string, button: HTMLButtonElement,
  status: HTMLElement, output: HTMLElement, apiKey?: string) {
  button.disabled = true;
  status.textContent = "Looking up the barcode…";
  const panel = output.closest("pre")!;
  panel.hidden = true;
  output.textContent = "";

  try {
    const response = await fetch(url, {
      cache: "no-store",
      credentials: "omit",
      headers: apiKey ? { "X-API-Key": apiKey } : undefined,
      signal: AbortSignal.timeout(15000),
    });
    const body = await response.json();
    output.textContent = JSON.stringify(body, null, 2);
    panel.hidden = false;
    status.textContent = response.ok ? "Product found."
      : response.status === 429 && !apiKey ? "Demo limit reached. Try again in a minute or get an API key."
      : body.error?.message || `Lookup failed (HTTP ${response.status}).`;
  } catch {
    status.textContent = "Couldn’t load the lookup response. Please try again.";
  } finally {
    button.disabled = false;
  }
}
