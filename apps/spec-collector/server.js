const express = require("express");
const path = require("path");
const fs = require("fs");

const app = express();
const PORT = process.env.PORT || 3000;
const SPECS_DIR = process.env.SPECS_DIR || path.join(__dirname, "specs");
const MAX_SPEC_CHARS = Number(process.env.MAX_SPEC_CHARS || 256 * 1024);

if (!fs.existsSync(SPECS_DIR)) {
  fs.mkdirSync(SPECS_DIR, { recursive: true });
}

app.use(express.static(path.join(__dirname, "public")));
app.use(express.json({ limit: "512kb" }));

app.post("/api/submit-spec", async (req, res) => {
  const text = req.body?.text;
  if (typeof text !== "string") {
    return res.status(400).json({ error: 'Expected JSON body { "text": string }' });
  }
  if (!text.trim()) {
    return res.status(400).json({ error: "Text must not be empty" });
  }
  if (text.length > MAX_SPEC_CHARS) {
    return res.status(400).json({ error: `Text exceeds ${MAX_SPEC_CHARS} characters` });
  }

  const specFilename = `spec-${Date.now()}.txt`;
  const specPath = path.join(SPECS_DIR, specFilename);

  try {
    await fs.promises.writeFile(specPath, text, "utf8");
    res.json({
      ok: true,
      specFilename,
      specPath,
      text,
    });
  } catch (err) {
    console.error("[submit-spec]", err);
    res.status(500).json({ error: err.message || "Failed to save file" });
  }
});

app.listen(PORT, "0.0.0.0", () => {
  console.log(`Spec collector listening on port ${PORT}; specs dir ${SPECS_DIR}`);
});
