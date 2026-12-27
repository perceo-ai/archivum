"use strict";
// Passkey calls shared by the console and the page that approves agents.
const passkeys = (() => {
  const decode = text => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), char => char.charCodeAt(0));
  const encode = buffer => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const known = list => (list || []).map(item => ({ ...item, id: decode(item.id) }));

  function plain(credential) {
    const response = {};
    for (const name of ["clientDataJSON", "attestationObject", "authenticatorData", "signature", "userHandle"])
      if (credential.response[name]) response[name] = encode(credential.response[name]);
    return { id: credential.id, rawId: encode(credential.rawId), type: credential.type, response, clientExtensionResults: {} };
  }
  async function post(path, body) {
    const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof answer.detail === "string" ? answer.detail : `Request failed (${response.status})`);
    return answer;
  }
  // The browser reports a closed prompt and "no passkey here" the same way, so say both.
  const friendly = error => error.name === "NotAllowedError" ? new Error("Cancelled, or there is no passkey for Archivum on this device.")
    : error.name === "InvalidStateError" ? new Error("This device already has a passkey for Archivum.") : error;

  async function use(body) {
    const options = await post("/v1/session/options", body);
    try {
      return plain(await navigator.credentials.get({ publicKey: { ...options, challenge: decode(options.challenge), allowCredentials: known(options.allowCredentials) } }));
    } catch (error) { throw friendly(error); }
  }
  async function add() {
    const options = await post("/v1/passkeys/options");
    let created;
    try {
      created = await navigator.credentials.create({ publicKey: { ...options, challenge: decode(options.challenge),
        user: { ...options.user, id: decode(options.user.id) }, excludeCredentials: known(options.excludeCredentials) } });
    } catch (error) { throw friendly(error); }
    return post("/v1/passkeys", { passkey: plain(created) });
  }
  return { use, add, post, supported: Boolean(window.PublicKeyCredential) };
})();

document.getElementById("approve-passkey")?.addEventListener("click", async event => {
  const button = event.currentTarget, form = document.getElementById("consent"), message = document.getElementById("consent-error");
  button.disabled = true; message.textContent = "";
  try {
    const answer = await passkeys.use({ purpose: "consent", request: form.elements.request.value });
    for (const [name, value] of [["passkey", JSON.stringify(answer)], ["decision", "approve"]]) {
      const field = document.createElement("input");
      field.type = "hidden"; field.name = name; field.value = value;
      form.append(field);
    }
    form.submit();
  } catch (error) { message.textContent = error.message; button.disabled = false; }
});
