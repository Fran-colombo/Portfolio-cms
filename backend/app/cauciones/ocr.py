"""Lee plazos y TNA desde una captura de la pantalla de cauciones."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_PLAZO = re.compile(
    r"(?P<hs>\d{1,3})\s*hs\b|(?P<dias>\d{1,3})\s*d[ií]as?\b",
    re.IGNORECASE,
)
# TNA típica de caución en pesos: 5–200, con punto o coma decimal.
_TNA = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d{1,2})?)(?![\d.])")
_FECHA = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_VOLUMEN = re.compile(r"\b\d{1,3}(?:\.\d{3}){2,}\b")
_BASURA = re.compile(
    r"colocar|tomar|var\s*\(?%?\)?|volumen|ticker|plazo|hora|tna|pesos\s*/\s*cauci[oó]n|cauci[oó]n\s*pesos",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OpcionPantalla:
    etiqueta: str
    dias: int
    tna: float
    bruto: str


def leer_opciones(image_bytes: bytes) -> tuple[list[OpcionPantalla], str]:
    texto = _ocr_texto(image_bytes)
    opciones = parsear_opciones(texto)
    if not opciones:
        # A veces el OCR parte mal las líneas: reintentar juntando todo.
        opciones = parsear_opciones(texto.replace("\n", " "))
    return opciones, texto


def parsear_opciones(texto: str) -> list[OpcionPantalla]:
    lineas = [ln.strip() for ln in texto.splitlines() if ln.strip()]
    halladas: list[OpcionPantalla] = []
    vistos: set[tuple[int, float]] = set()

    # 1) Una línea con plazo + TNA.
    for linea in lineas:
        opcion = _opcion_de_linea(linea)
        if not opcion:
            continue
        clave = (opcion.dias, round(opcion.tna, 4))
        if clave in vistos:
            continue
        vistos.add(clave)
        halladas.append(opcion)

    # 2) OCR tipo Balanz: plazo en una línea y TNA en las siguientes.
    for index, linea in enumerate(lineas):
        plazo = _PLAZO.search(_BASURA.sub(" ", linea))
        if not plazo:
            continue
        dias, etiqueta = _dias_de_plazo(plazo)
        clave_dias = dias
        if any(item.dias == clave_dias for item in halladas):
            continue
        ventana = " ".join(lineas[index : index + 6])
        ventana = _FECHA.sub(" ", ventana)
        ventana = _VOLUMEN.sub(" ", ventana)
        ventana = _BASURA.sub(" ", ventana)
        # TNA después del plazo en la ventana.
        cola = ventana[ventana.lower().find(plazo.group(0).lower()) + len(plazo.group(0)) :]
        tna = _mejor_tna(cola) or _mejor_tna(ventana)
        if tna is None:
            continue
        clave = (dias, round(tna, 4))
        if clave in vistos:
            continue
        vistos.add(clave)
        halladas.append(OpcionPantalla(etiqueta=etiqueta, dias=dias, tna=tna, bruto=ventana))

    if len(halladas) >= 2:
        return sorted(halladas, key=lambda item: item.dias)

    # 3) Fallback: texto corrido.
    return _opciones_desde_texto(texto, vistos)


def _opcion_de_linea(linea: str) -> OpcionPantalla | None:
    limpia = _FECHA.sub(" ", linea)
    limpia = _VOLUMEN.sub(" ", limpia)
    limpia = _BASURA.sub(" ", limpia)
    plazo = _PLAZO.search(limpia)
    if not plazo:
        return None
    dias, etiqueta = _dias_de_plazo(plazo)
    cola = limpia[plazo.end() :]
    tna = _mejor_tna(cola)
    if tna is None:
        # A veces la TNA queda antes del plazo por columnas revueltas.
        tna = _mejor_tna(limpia[: plazo.start()])
    if tna is None:
        return None
    return OpcionPantalla(etiqueta=etiqueta, dias=dias, tna=tna, bruto=linea)


def _opciones_desde_texto(texto: str, ya: set[tuple[int, float]]) -> list[OpcionPantalla]:
    limpia = _FECHA.sub(" ", texto)
    limpia = _VOLUMEN.sub(" ", limpia)
    limpia = _BASURA.sub(" ", limpia)
    limpia = re.sub(r"[ \t]+", " ", limpia)

    resultados: list[OpcionPantalla] = []
    for match in _PLAZO.finditer(limpia):
        dias, etiqueta = _dias_de_plazo(match)
        ventana = limpia[match.end() : match.end() + 40]
        tna = _mejor_tna(ventana)
        if tna is None:
            continue
        clave = (dias, round(tna, 4))
        if clave in ya:
            continue
        ya.add(clave)
        resultados.append(
            OpcionPantalla(etiqueta=etiqueta, dias=dias, tna=tna, bruto=match.group(0) + " " + str(tna))
        )
    return resultados


def _dias_de_plazo(match: re.Match) -> tuple[int, str]:
    if match.group("hs"):
        horas = int(match.group("hs"))
        dias = max(1, (horas + 23) // 24)
        return dias, f"{horas}hs"
    dias = int(match.group("dias"))
    return dias, f"{dias} días"


def _mejor_tna(fragmento: str) -> float | None:
    """Elige TNA entre candidatos; evita tomar Var% chica si también está la TNA real."""
    candidatos: list[float] = []
    for match in _TNA.finditer(fragmento):
        raw = match.group(1).replace(",", ".")
        try:
            valor = float(raw)
        except ValueError:
            continue
        # Filtra porcentajes basura (0,00) y números de fecha/volumen residuales.
        if 5.0 <= valor <= 200.0:
            candidatos.append(valor)
    if not candidatos:
        return None
    # Banda típica caución pesos: si hay varias, preferí la más alta (TNA > Var).
    serios = [valor for valor in candidatos if valor >= 15.0]
    if serios:
        return max(serios)
    return candidatos[0]


def _ocr_texto(image_bytes: bytes) -> str:
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        logger.exception("No se pudo importar RapidOCR")
        raise RuntimeError(
            "El lector de pantallas no arranca en el backend "
            f"({exc}). Rebuild del contenedor con opencv-python-headless."
        ) from exc

    try:
        from PIL import Image, ImageOps, ImageFilter
    except ImportError as exc:
        raise RuntimeError("Falta Pillow para leer la foto.") from exc

    image = Image.open(io.BytesIO(image_bytes))
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    # Agrandar + contraste: las tablas de home banking salen más legibles.
    width, height = image.size
    if width < 1600:
        scale = 2 if width < 900 else 1.5
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)
    processed = ImageOps.grayscale(image)
    processed = ImageOps.autocontrast(processed)
    processed = processed.filter(ImageFilter.SHARPEN)

    engine = RapidOCR()
    result, _ = engine(processed)
    if not result:
        result, _ = engine(image)

    if not result:
        return ""

    # Cada ítem: [box, text, score]
    lineas = []
    for item in result:
        if len(item) < 2:
            continue
        texto = (item[1] or "").strip()
        if texto:
            lineas.append(texto)
    return "\n".join(lineas)
