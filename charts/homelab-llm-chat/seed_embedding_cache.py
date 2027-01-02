"""Copy the verified MiniLM snapshot out of the pinned Open WebUI image."""

import hashlib
import shutil
import sys
from pathlib import Path

REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
REPO = "models--sentence-transformers--all-MiniLM-L6-v2"
IMAGE_CACHE = Path("/app/backend/data/cache/embedding/models")

# Upstream revision files verified against the image. Use safetensors weights.
SHA256SUMS = """\
4be450dde3b0273bb9787637cfbd28fe04a7ba6ab9d36ac48e92b11e350ffc23  1_Pooling/config.json
dcd602d2fd35c203a247304a06fec6654a12f7941b739f9221a064fe8dc3b7f0  README.md
953f9c0d463486b10a6871cc2fd59f223b2c70184f49815e7efbcab5d8908b41  config.json
061ca9d39661d6c6d6de5ba27f79a1cd5770ea247f8d46412a68a498dc5ac9f3  config_sentence_transformers.json
53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db  model.safetensors
84e40c8e006c9b1d6c122e02cba9b02458120b5fb0c87b746c41e0207cf642cf  modules.json
fc1993fde0a95c24ec6c022539d41cf6e2f7c9721e5415d6fb6897472a9cd4b7  sentence_bert_config.json
303df45a03609e4ead04bc3dc1536d0ab19b5358db685b6f3da123d05ec200e3  special_tokens_map.json
be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037  tokenizer.json
acb92769e8195aabd29b7b2137a9e6d6e25c476a4f15aa4355c233426c61576b  tokenizer_config.json
07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3  vocab.txt
"""


def seed(destination):
    source = IMAGE_CACHE / REPO / "snapshots" / REVISION
    repository = destination / REPO
    snapshot = repository / "snapshots" / REVISION
    for entry in SHA256SUMS.splitlines():
        expected, name = entry.split(maxsplit=1)
        with (source / name).open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                raise ValueError(f"Unexpected bytes in MiniLM {REVISION}: {name}")
        target = snapshot / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)

    # Open WebUI resolves the stored model ID through the local Hub cache.
    refs = repository / "refs"
    refs.mkdir(exist_ok=True)
    (refs / "main").write_text(REVISION, encoding="utf-8")


if __name__ == "__main__":
    seed(Path(sys.argv[1]))
