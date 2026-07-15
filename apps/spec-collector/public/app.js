(function () {
  "use strict";

  const specText = document.getElementById("specText");
  const specSubmitBtn = document.getElementById("specSubmitBtn");
  const specStatus = document.getElementById("specStatus");

  function setStatus(message, kind) {
    specStatus.textContent = message || "";
    specStatus.classList.remove("error", "success");
    if (kind) specStatus.classList.add(kind);
  }

  specSubmitBtn.addEventListener("click", async () => {
    const text = specText.value;
    specSubmitBtn.disabled = true;
    setStatus("Saving…");

    try {
      const res = await fetch("/api/submit-spec", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      const data = await res.json().catch(() => ({}));

      if (!res.ok) {
        throw new Error(data.error || res.statusText || "Save failed");
      }

      setStatus(`Saved as ${data.specFilename || "file"}.`, "success");
      specText.value = "";
    } catch (e) {
      setStatus(e.message || "Save failed.", "error");
    } finally {
      specSubmitBtn.disabled = false;
    }
  });
})();
