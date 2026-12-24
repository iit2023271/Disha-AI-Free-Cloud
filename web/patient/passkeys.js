"use strict";
// WebAuthn JSON helpers, including older mobile browsers without parse...FromJSON.
window.dishaPasskey = async (audience, invitation) => {
  if (!window.isSecureContext || !window.PublicKeyCredential || !navigator.credentials)
    throw Error("Passkeys need a supported browser and HTTPS. Try your device’s main browser.");
  const request = async (path, data) => {
    const response = await fetch("/api/auth/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      credentials: "same-origin",
      body: JSON.stringify(data),
    });
    if (!response.ok)
      throw Error(
        response.status >= 500
          ? "The server may be waking up. Wait a minute and try again."
          : response.status === 429
            ? "Too many requests. Try again in one minute."
            : path === "begin"
              ? "Check the invitation, account type and expiry."
              : "Passkey verification failed. Check the account and try again.",
      );
    return response.json();
  };
  const unpack = (s) =>
    Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const pack = (b) =>
    btoa(String.fromCharCode(...new Uint8Array(b)))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
  const { options, ticket } = await request("begin", { audience, invitation: invitation || null });
  options.challenge = unpack(options.challenge);
  if (options.user) options.user.id = unpack(options.user.id);
  const cred = await navigator.credentials[invitation ? "create" : "get"]({ publicKey: options });
  if (!cred) throw Error("No passkey selected.");
  const payload = {
    id: cred.id,
    rawId: pack(cred.rawId),
    type: cred.type,
    response: { clientDataJSON: pack(cred.response.clientDataJSON) },
  };
  for (const field of invitation
    ? ["attestationObject"]
    : ["authenticatorData", "signature", "userHandle"])
    if (cred.response[field]) payload.response[field] = pack(cred.response[field]);
  return request("finish", { ticket, response: payload });
};
