import hashlib
import json
import os
import shutil
import tarfile
import tempfile
from functools import lru_cache
from pathlib import Path

import requests


MODEL_ARCHIVE = "sentiment-onnx-opset18.tar"
CHECKSUM_ASSET = MODEL_ARCHIVE + ".sha256"
GITHUB_REPOSITORY = "Pah-0/objection_engine"
MODEL_FILES = {
    "config.json",
    "model.onnx",
    "sentencepiece.bpe.model",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
}


def _latest_model_directory() -> Path:
    repository = os.getenv("OE_SENTIMENT_MODEL_REPOSITORY", GITHUB_REPOSITORY)
    cache_root = Path(
        os.getenv("OE_SENTIMENT_CACHE_DIR", Path.home() / ".cache")
    ) / "objection_engine" / "sentiment"
    cache_root.mkdir(parents=True, exist_ok=True)

    response = requests.get(
        f"https://api.github.com/repos/{repository}/releases/latest",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "objection-engine",
        },
        timeout=(15, 30),
    )
    if response.status_code == 404:
        raise RuntimeError(
            f"No published GitHub release found for {repository}; publish a release "
            "to build and attach the sentiment ONNX model."
        )
    response.raise_for_status()
    release = response.json()
    tag = release["tag_name"]
    cache_dir = cache_root / hashlib.sha256(tag.encode("utf-8")).hexdigest()
    model_dir = cache_dir / "model"
    if all((model_dir / name).is_file() for name in MODEL_FILES):
        return model_dir

    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    archive_asset = assets.get(MODEL_ARCHIVE)
    checksum_asset = assets.get(CHECKSUM_ASSET)
    if archive_asset is None or checksum_asset is None:
        raise RuntimeError(
            f"Release {tag} does not have {MODEL_ARCHIVE} and its SHA-256 file. "
            "Wait for the sentiment model export workflow to finish."
        )

    checksum_response = requests.get(
        checksum_asset["browser_download_url"], timeout=(15, 60)
    )
    checksum_response.raise_for_status()
    expected_hash = checksum_response.text.split()[0].lower()
    if len(expected_hash) != 64 or any(
        char not in "0123456789abcdef" for char in expected_hash
    ):
        raise RuntimeError(f"Invalid SHA-256 asset in release {tag}.")

    download = tempfile.NamedTemporaryFile(
        dir=cache_root, prefix="sentiment-", suffix=".tar", delete=False
    )
    download_path = Path(download.name)
    digest = hashlib.sha256()
    try:
        with requests.get(
            archive_asset["browser_download_url"],
            stream=True,
            timeout=(15, 120),
        ) as archive_response:
            archive_response.raise_for_status()
            with download:
                for chunk in archive_response.iter_content(chunk_size=8 * 1024 * 1024):
                    if chunk:
                        download.write(chunk)
                        digest.update(chunk)

        if digest.hexdigest() != expected_hash:
            raise RuntimeError(f"SHA-256 verification failed for release {tag}.")

        staging_dir = Path(tempfile.mkdtemp(dir=cache_root, prefix="sentiment-model-"))
        try:
            with tarfile.open(download_path, "r:") as archive:
                extracted = set()
                for member in archive.getmembers():
                    name = member.name.removeprefix("./").rstrip("/")
                    if not name or name == ".":
                        continue
                    if name not in MODEL_FILES or not member.isfile():
                        raise RuntimeError(
                            f"Unexpected file in sentiment model archive: {member.name}"
                        )
                    source = archive.extractfile(member)
                    if source is None:
                        raise RuntimeError(f"Unable to read model file {name}.")
                    with source, (staging_dir / name).open("wb") as destination:
                        shutil.copyfileobj(source, destination)
                    extracted.add(name)

            if not MODEL_FILES.issubset(extracted):
                missing = ", ".join(sorted(MODEL_FILES - extracted))
                raise RuntimeError(f"Sentiment model archive is missing: {missing}.")

            if cache_dir.exists():
                shutil.rmtree(cache_dir)
            cache_dir.mkdir(parents=True)
            staging_dir.replace(model_dir)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
    finally:
        download_path.unlink(missing_ok=True)

    return model_dir


@lru_cache(maxsize=1)
def _load_model():
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    model_dir = _latest_model_directory()
    config = json.loads((model_dir / "config.json").read_text())
    labels = {int(index): label for index, label in config["id2label"].items()}
    tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    session = ort.InferenceSession(
        str(model_dir / "model.onnx"), providers=["CPUExecutionProvider"]
    )
    return np, tokenizer, session, labels


def hf_sentiment(text: str) -> dict:
    np, tokenizer, session, labels = _load_model()
    encoding = tokenizer.encode(text)
    values = {
        "input_ids": np.asarray([encoding.ids], dtype=np.int64),
        "attention_mask": np.asarray([encoding.attention_mask], dtype=np.int64),
    }
    model_inputs = {item.name: values[item.name] for item in session.get_inputs()}
    logits = session.run(None, model_inputs)[0][0]
    scores = np.exp(logits - np.max(logits))
    scores /= np.sum(scores)
    index = int(np.argmax(scores))
    return {"label": labels[index], "score": float(scores[index])}
