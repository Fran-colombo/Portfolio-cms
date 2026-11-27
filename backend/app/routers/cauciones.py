from collections import defaultdict
from datetime import date as date_cls
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app.cauciones.alerts import smtp_configurado
from app.cauciones.calc import estado as estado_de
from app.cauciones.calc import clave_mas_eficiente, evaluar, proyectar
from app.cauciones.calendar import load_holidays, years_covering
from app.cauciones.clock import ahora_art
from app.cauciones.dolar import cotizaciones, precio_valuacion
from app.cauciones.ocr import leer_opciones
from app.cauciones.service import (
    acumulado,
    acreditar_vencidas,
    book_for,
    clave_persona,
    mercado,
    mover_caja,
    patrimonio,
    presentar,
    presentar_otra,
)
from app.database import get_db
from app.dependencies import get_current_admin
from app.models.caucion import Caucion
from app.models.persona import OtraInversion, Persona
from app.models.user import User
from app.schemas.caucion import (
    CajaIn,
    CaucionCalcIn,
    CaucionGuardada,
    CaucionIn,
    Comparacion,
    ComparacionFoto,
    CompararIn,
    ListaCauciones,
    OtraIn,
    OtraOut,
    Perfil,
    PersonaIn,
    PersonaOut,
    Proyeccion,
    ProyeccionIn,
    ResultadoCaucion,
)

router = APIRouter(prefix="/api/admin/cauciones", tags=["cauciones"])


def _hoy():
    return ahora_art().date()


def _get_caucion(db: Session, caucion_id: int) -> Caucion:
    row = db.query(Caucion).filter(Caucion.id == caucion_id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Caución no encontrada")
    return row


def _get_persona(db: Session, persona_id: int) -> Persona:
    row = db.query(Persona).filter(Persona.id == persona_id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Persona no encontrada")
    return row


def _get_otra(db: Session, otra_id: int) -> OtraInversion:
    row = db.query(OtraInversion).filter(OtraInversion.id == otra_id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inversión no encontrada")
    return row


def _nombre_libre(db: Session, nombre: str, excepto: int | None = None) -> None:
    clave = clave_persona(nombre)
    for otra in db.query(Persona).all():
        if otra.id != excepto and clave_persona(otra.nombre) == clave:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ya existe una persona con ese nombre")


def _copiar_perfil(persona: Persona) -> None:
    for row in persona.cauciones:
        row.persona = persona.nombre
        row.email = persona.email or ""


def _persona_out(row: Persona) -> dict:
    return {
        "id": row.id,
        "nombre": row.nombre,
        "email": row.email or "",
        "caja": float(row.caja or 0),
    }


def _armar(db: Session) -> dict:
    hoy = _hoy()
    dolar = cotizaciones()
    precio = precio_valuacion()
    personas = db.query(Persona).order_by(Persona.nombre).all()
    rows = db.query(Caucion).order_by(Caucion.fecha_inicio.desc(), Caucion.id.desc()).all()
    book = book_for(rows, hoy)
    if acreditar_vencidas(db, rows, hoy, book):
        for persona in personas:
            db.refresh(persona)
        for row in rows:
            db.refresh(row)

    otras = db.query(OtraInversion).order_by(OtraInversion.nombre, OtraInversion.id).all()
    items = [presentar(row, hoy, book) for row in rows]
    por_persona: dict[int, list] = defaultdict(list)
    for item in items:
        if item["persona_id"] is not None:
            por_persona[item["persona_id"]].append(item)
    otras_por: dict[int, list] = defaultdict(list)
    for otra in otras:
        otras_por[otra.persona_id].append(presentar_otra(otra, precio))

    perfiles = []
    for persona in personas:
        chunk = por_persona.get(persona.id, [])
        otras_chunk = otras_por.get(persona.id, [])
        perfiles.append(
            {
                "id": persona.id,
                "nombre": persona.nombre,
                "email": persona.email or "",
                "caja": float(persona.caja or 0),
                "cauciones": chunk,
                "otras": otras_chunk,
                "patrimonio": patrimonio(persona.caja, chunk, otras_chunk, precio),
                "acumulado": acumulado(chunk, hoy),
            }
        )
    return {
        "items": items,
        "perfiles": perfiles,
        "acumulado": acumulado(items, hoy),
        "referencia": mercado(),
        "dolar": dolar,
        "feriados_disponibles": book.available,
        "smtp_configurado": smtp_configurado(),
    }


@router.get("", response_model=ListaCauciones)
def list_cauciones(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    return _armar(db)


@router.get("/personas", response_model=list[Perfil])
def list_personas(
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    return _armar(db)["perfiles"]


@router.post("/personas", response_model=PersonaOut, status_code=status.HTTP_201_CREATED)
def create_persona(
    payload: PersonaIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    _nombre_libre(db, payload.nombre)
    row = Persona(nombre=payload.nombre, email=str(payload.email), caja=0)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _persona_out(row)


@router.put("/personas/{persona_id}", response_model=PersonaOut)
def update_persona(
    persona_id: int,
    payload: PersonaIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_persona(db, persona_id)
    _nombre_libre(db, payload.nombre, excepto=row.id)
    row.nombre = payload.nombre
    row.email = str(payload.email)
    _copiar_perfil(row)
    db.commit()
    db.refresh(row)
    return _persona_out(row)


@router.put("/personas/{persona_id}/caja", response_model=PersonaOut)
def update_caja(
    persona_id: int,
    payload: CajaIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_persona(db, persona_id)
    row.caja = payload.caja
    db.commit()
    db.refresh(row)
    return _persona_out(row)


@router.get("/personas/{persona_id}/otras", response_model=list[OtraOut])
def list_otras(
    persona_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    persona = _get_persona(db, persona_id)
    precio = precio_valuacion()
    ordenadas = sorted(persona.otras, key=lambda item: (item.nombre.casefold(), item.id))
    return [presentar_otra(otra, precio) for otra in ordenadas]


@router.post("/personas/{persona_id}/otras", response_model=OtraOut, status_code=status.HTTP_201_CREATED)
def create_otra(
    persona_id: int,
    payload: OtraIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    _get_persona(db, persona_id)
    row = OtraInversion(
        persona_id=persona_id,
        nombre=payload.nombre,
        moneda=payload.moneda,
        monto=payload.monto,
        updated_at=ahora_art(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return presentar_otra(row, precio_valuacion())


@router.put("/otras/{otra_id}", response_model=OtraOut)
def update_otra(
    otra_id: int,
    payload: OtraIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_otra(db, otra_id)
    row.nombre = payload.nombre
    row.moneda = payload.moneda
    row.monto = payload.monto
    row.updated_at = ahora_art()
    db.commit()
    db.refresh(row)
    return presentar_otra(row, precio_valuacion())


@router.delete("/otras/{otra_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_otra(
    otra_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_otra(db, otra_id)
    db.delete(row)
    db.commit()


@router.post("", response_model=CaucionGuardada, status_code=status.HTTP_201_CREATED)
def create_caucion(
    payload: CaucionIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    persona = _get_persona(db, payload.persona_id)
    hoy = _hoy()
    book = load_holidays(years_covering(payload.fecha_inicio, payload.dias))
    preview = evaluar(payload.monto, payload.tna, payload.dias, payload.fecha_inicio, book)
    ya_vencida = estado_de(
        preview["fecha_vencimiento"],
        preview["fecha_renovacion"],
        hoy,
        False,
    ) != "vigente"

    if not ya_vencida:
        mover_caja(persona, -payload.monto)

    row = Caucion(
        persona_id=persona.id,
        persona=persona.nombre,
        email=persona.email or "",
        monto=payload.monto,
        tna=payload.tna,
        dias=payload.dias,
        fecha_inicio=payload.fecha_inicio,
        acreditada_at=ahora_art() if ya_vencida else None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return presentar(row, hoy, book)


@router.put("/{caucion_id}", response_model=CaucionGuardada)
def update_caucion(
    caucion_id: int,
    payload: CaucionIn,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_caucion(db, caucion_id)
    persona = _get_persona(db, payload.persona_id)
    cambia_plazo = row.fecha_inicio != payload.fecha_inicio or row.dias != payload.dias
    if row.acreditada_at is None:
        if row.persona_id == persona.id:
            mover_caja(persona, row.monto - payload.monto)
        else:
            anterior = _get_persona(db, row.persona_id) if row.persona_id else None
            if anterior:
                mover_caja(anterior, row.monto)
            mover_caja(persona, -payload.monto)
    row.persona_id = persona.id
    row.persona = persona.nombre
    row.email = persona.email or ""
    row.monto = payload.monto
    row.tna = payload.tna
    row.dias = payload.dias
    row.fecha_inicio = payload.fecha_inicio
    if cambia_plazo:
        row.notified_at = None
    db.commit()
    db.refresh(row)
    hoy = _hoy()
    book = book_for([row], hoy)
    acreditar_vencidas(db, [row], hoy, book)
    db.refresh(row)
    if row.perfil:
        db.refresh(row.perfil)
    return presentar(row, hoy, book)


@router.delete("/{caucion_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_caucion(
    caucion_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    row = _get_caucion(db, caucion_id)
    if row.acreditada_at is None and row.persona_id:
        persona = _get_persona(db, row.persona_id)
        mover_caja(persona, row.monto)
    db.delete(row)
    db.commit()


@router.post("/calcular", response_model=ResultadoCaucion)
def calcular(
    payload: CaucionCalcIn,
    _: User = Depends(get_current_admin),
):
    book = load_holidays(years_covering(payload.fecha_inicio, payload.dias))
    return evaluar(payload.monto, payload.tna, payload.dias, payload.fecha_inicio, book)


@router.post("/proyectar", response_model=Proyeccion)
def proyectar_caucion(
    payload: ProyeccionIn,
    _: User = Depends(get_current_admin),
):
    book = load_holidays(years_covering(payload.fecha_inicio, payload.durante + payload.cada))
    try:
        return proyectar(
            payload.monto,
            payload.tna,
            payload.cada,
            payload.durante,
            payload.fecha_inicio,
            book,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _comparar_items(items: list[dict], book) -> dict:
    mas_eficiente = sorted(items, key=clave_mas_eficiente)
    mas_plata = sorted(items, key=lambda item: (-item["interes"], -item["tna_efectiva"]))
    return {
        "items": items,
        "mas_eficiente": mas_eficiente,
        "mas_plata": mas_plata,
        "referencia": mercado(),
        "feriados_disponibles": book.available,
    }


def _motivo_ganadora(ganadora: dict) -> str:
    etiqueta = f"{ganadora['dias']} días al {ganadora['tna']:g}%"
    efectiva = f"efectiva {ganadora['tna_efectiva']:g}%"
    interes = f"Interés estimado {ganadora['interes']}."
    if ganadora["veredicto"] in ("No conviene", "Poco premio"):
        return (
            f"Ninguna paga un buen premio. Mejor la más corta: {etiqueta} ({efectiva}) "
            f"y renovar en la próxima rueda. {interes}"
        )
    return (
        f"Lo más rentable según tasa efectiva y veredicto: {etiqueta} ({efectiva}). {interes}"
    )


@router.post("/comparar", response_model=Comparacion)
def comparar(
    payload: CompararIn,
    _: User = Depends(get_current_admin),
):
    years: set[int] = set()
    for item in payload.items:
        years.update(years_covering(item.fecha_inicio, item.dias))
    book = load_holidays(years)
    items = [
        evaluar(item.monto, item.tna, item.dias, item.fecha_inicio, book)
        for item in payload.items
    ]
    return _comparar_items(items, book)


@router.post("/comparar-foto", response_model=ComparacionFoto)
async def comparar_foto(
    foto: UploadFile = File(...),
    monto: Decimal = Form(...),
    fecha_inicio: date_cls | None = Form(None),
    _: User = Depends(get_current_admin),
):
    if monto <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El monto tiene que ser mayor a cero")
    content_type = (foto.content_type or "").lower()
    if content_type and not content_type.startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Subí una imagen (captura de pantalla)")
    raw = await foto.read()
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La imagen vino vacía")
    if len(raw) > 12 * 1024 * 1024:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La imagen pesa demasiado (máx. 12 MB)")

    try:
        opciones, _texto = leer_opciones(raw)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No pude leer la captura. Probá con un recorte más claro de la tabla.",
        ) from exc

    if len(opciones) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No encontré al menos dos plazos con TNA. Recortá la tabla (Plazo + TNA) y volvé a subir.",
        )

    inicio = fecha_inicio or _hoy()
    years: set[int] = set()
    for opcion in opciones:
        years.update(years_covering(inicio, opcion.dias))
    book = load_holidays(years)
    items = [
        evaluar(monto, Decimal(str(opcion.tna)), opcion.dias, inicio, book)
        for opcion in opciones
    ]
    # Etiqueta el resumen con el plazo leído de la foto.
    for item, opcion in zip(items, opciones):
        item["resumen"] = f"{opcion.etiqueta} · TNA {opcion.tna:g}% · {item['resumen']}"

    base = _comparar_items(items, book)
    ganadora = base["mas_eficiente"][0]
    return {
        **base,
        "leidas": [{"etiqueta": o.etiqueta, "dias": o.dias, "tna": o.tna} for o in opciones],
        "ganadora": ganadora,
        "ganadora_motivo": _motivo_ganadora(ganadora),
    }
