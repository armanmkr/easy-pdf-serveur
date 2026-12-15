import os, re, uuid, shutil, tempfile, subprocess
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter

app = FastAPI(title="Easy PDF API", version="1.1.0")
MAX_BYTES = int(os.getenv("MAX_UPLOAD_MB", "25")) * 1024 * 1024
ALLOWED = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".txt", ".html", ".htm", ".csv"}
JOBS = Path("/tmp/easypdf")
JOBS.mkdir(exist_ok=True)


def safe_stem(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")
    return (stem or "document")[:80]


def store_result(path: Path) -> dict:
    token = uuid.uuid4().hex
    final_name = f"{token}.pdf"
    shutil.copyfile(path, JOBS / final_name)
    return {"filename": final_name, "download_url": f"/download/{final_name}"}


def read_upload_limited(upload: UploadFile, destination: Path):
    size = 0
    with destination.open("wb") as target:
        while True:
            chunk = upload.file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BYTES:
                raise HTTPException(413, f"Fichier trop volumineux (maximum {MAX_BYTES // (1024*1024)} Mo).")
            target.write(chunk)
    if size == 0:
        raise HTTPException(400, "Le fichier est vide.")


def image_to_pdf(src: Path, dest: Path):
    frames = []
    try:
        with Image.open(src) as im:
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                frames.append(ImageOps.exif_transpose(im.copy()).convert("RGB"))
        if not frames:
            raise ValueError("Image vide")
        frames[0].save(dest, "PDF", save_all=True, append_images=frames[1:], resolution=150.0)
    finally:
        for frame in frames:
            frame.close()


def office_to_pdf(src: Path, dest: Path, outdir: Path):
    profile = f"file:///tmp/lo-profile-{uuid.uuid4().hex}"
    command = ["libreoffice", "-env:UserInstallation=" + profile, "--headless", "--convert-to", "pdf", "--outdir", str(outdir), str(src)]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "La conversion a dépassé le temps autorisé.")
    generated = outdir / (src.stem + ".pdf")
    if completed.returncode != 0 or not generated.exists():
        raise HTTPException(422, "Ce fichier ne peut pas être converti. Vérifiez qu'il n'est pas protégé ou endommagé.")
    if generated.resolve() != dest.resolve():
        shutil.move(str(generated), str(dest))


@app.get("/health")
def health():
    return {"status": "ok", "version": "1.1.0"}


@app.post("/convert")
def convert(file: UploadFile = File(...)):
    original = Path(file.filename or "document")
    ext = original.suffix.lower()
    if ext not in ALLOWED:
        raise HTTPException(415, "Format non pris en charge pour le moment.")
    job_dir = Path(tempfile.mkdtemp(prefix="job-", dir=JOBS))
    try:
        src = job_dir / ("source" + ext)
        read_upload_limited(file, src)
        with src.open("rb") as f:
            head = f.read(16)
        dest = job_dir / (safe_stem(original.name) + ".pdf")
        if ext == ".pdf":
            if not head.startswith(b"%PDF-"):
                raise HTTPException(415, "Le contenu ne semble pas être un PDF valide.")
            shutil.copyfile(src, dest)
        elif ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif"}:
            try:
                image_to_pdf(src, dest)
            except Exception:
                raise HTTPException(422, "Impossible de lire cette image.")
        else:
            office_to_pdf(src, dest, job_dir)
        return store_result(dest)
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)
        file.file.close()


@app.post("/compress")
def compress(file: UploadFile = File(...), quality: str = "balanced"):
    if quality not in {"light", "balanced", "strong"}:
        raise HTTPException(400, "Niveau de compression invalide.")
    if Path(file.filename or "").suffix.lower() != ".pdf":
        raise HTTPException(415, "Sélectionnez un fichier PDF à compresser.")
    job_dir = Path(tempfile.mkdtemp(prefix="compress-", dir=JOBS))
    try:
        src = job_dir / "source.pdf"
        read_upload_limited(file, src)
        try:
            reader = PdfReader(str(src), strict=True)
            if reader.is_encrypted:
                raise HTTPException(422, "Les PDF protégés par mot de passe ne peuvent pas être compressés.")
            dest = job_dir / "compressed.pdf"
            # Ghostscript performs real image downsampling; retain a lossless rewrite fallback.
            presets = {"light": "/printer", "balanced": "/ebook", "strong": "/screen"}
            gs = shutil.which("gs")
            if gs:
                command = [gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4",
                           "-dPDFSETTINGS=" + presets[quality], "-dNOPAUSE", "-dBATCH",
                           "-dQUIET", "-sOutputFile=" + str(dest), str(src)]
                try:
                    completed = subprocess.run(command, capture_output=True, timeout=120)
                except subprocess.TimeoutExpired:
                    raise HTTPException(422, "La compression a dépassé le temps autorisé.")
                if completed.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
                    raise HTTPException(422, "Impossible de compresser ce PDF.")
            else:
                writer = PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                writer.add_metadata({"/Producer": "Easy PDF"})
                with dest.open("wb") as out:
                    writer.write(out)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "Ce PDF est illisible ou endommagé.")
        result = store_result(dest)
        result["original_bytes"] = src.stat().st_size
        result["compressed_bytes"] = dest.stat().st_size
        result["note"] = "Optimisation sans dégradation des images ; le gain dépend du PDF source."
        return result
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)
        file.file.close()


@app.get("/download/{filename}")
def download(filename: str):
    if not re.fullmatch(r"[a-f0-9]{32}\.pdf", filename):
        raise HTTPException(404, "Fichier introuvable.")
    path = JOBS / filename
    if not path.exists():
        raise HTTPException(404, "Fichier expiré ou introuvable.")
    return FileResponse(path, media_type="application/pdf", filename="Easy-PDF.pdf", background=BackgroundTask(lambda: path.unlink(missing_ok=True)))
