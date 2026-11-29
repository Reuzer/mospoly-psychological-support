from uuid import UUID

from fastapi import HTTPException, APIRouter, Query, Depends, status
from starlette.status import (
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from psychohelp.schemas.errors import error_responses
from psychohelp.config.logging import get_logger
from psychohelp.services.psychologists import (
    get_psychologist_by_id,
    get_psychologist_by_user_id,
    get_psychologists as srv_get_psychologists,
    update_own_psychologist,
    create_psychologist,
    delete_psychologist,
)
from psychohelp.repositories.psychologists.exceptions import (
    UserNotFoundForPsychologistException,
    PsychologistRoleNotFoundException,
    PsychologistAlreadyExistsException,
    PsychologistHasAppointmentsException,
)
from psychohelp.schemas.psychologists import (
    PsychologistResponse, PsychologistCreateRequest, PsychologistUpdateRequest,
)
from psychohelp.services.rbac.permissions import require_permission, user_has_permission
from psychohelp.constants.rbac import PermissionCode, RoleCode
from psychohelp.dependencies.auth import get_current_user
from psychohelp.models.users import User
from psychohelp.schemas.psychologists import PsychologistScheduleResponse, ScheduleSlot

from typing import Optional
from datetime import datetime, date as date_type, time, timezone, timedelta
from psychohelp.config.config import get_async_db
from psychohelp.models.psychologists import Psychologist
from psychohelp.models.appointments import Appointment, AppointmentStatus
from sqlalchemy import select

logger = get_logger(__name__)
router = APIRouter(prefix="/therapists", tags=["therapists"])


async def _require_psychologist(current_user: User = Depends(get_current_user)) -> User:
    if not any(role.code == RoleCode.PSYCHOLOGIST for role in current_user.roles):
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Требуется роль психолога")
    return current_user


@router.get("/me", responses=error_responses(401, 403, 404), response_model=PsychologistResponse)
async def get_own_psychologist(current_user: User = Depends(_require_psychologist)) -> PsychologistResponse:
    """Получить собственный профессиональный профиль."""
    psychologist = await get_psychologist_by_user_id(current_user.id)
    if psychologist is None:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Профиль психолога не найден")
    return PsychologistResponse.from_orm_psychologist(psychologist)


@router.patch("/me", responses=error_responses(401, 403, 404), response_model=PsychologistResponse)
async def patch_own_psychologist(
    data: PsychologistUpdateRequest,
    current_user: User = Depends(_require_psychologist),
) -> PsychologistResponse:
    """Обновить переданные поля собственного профессионального профиля."""
    psychologist = await update_own_psychologist(current_user.id, data.model_dump(exclude_unset=True))
    if psychologist is None:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Профиль психолога не найден")
    return PsychologistResponse.from_orm_psychologist(psychologist)


@router.get(
    "/{psychologist_id}",
    responses=error_responses(404),
    response_model=PsychologistResponse,
    summary="Получить психолога по ID",
    description=(
        "Возвращает профиль психолога и связанные данные пользователя по ID профиля психолога. "
        "Авторизация не требуется."
    ),
)
async def get_psychologist(psychologist_id: UUID) -> PsychologistResponse:
    """Получить информацию о конкретном психологе по ID"""
    psychologist = await get_psychologist_by_id(psychologist_id)
    if psychologist is None:
        logger.warning(f"Psychologist not found: {psychologist_id}")
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Psychologist not found")
    
    logger.info(f"Psychologist retrieved: {psychologist_id}")
    return PsychologistResponse.from_orm_psychologist(psychologist)


@router.get(
    "/",
    response_model=list[PsychologistResponse],
    summary="Получить список психологов",
    description=(
        "Возвращает профили психологов с пагинацией: skip задаёт число пропускаемых записей, take "
        "— размер выборки. Авторизация не требуется."
    ),
)
async def get_psychologists(
    skip: int = Query(0, ge=0, description="Количество записей для пропуска"),
    take: int = Query(10, gt=0, le=100, description="Количество записей для получения")
) -> list[PsychologistResponse]:
    """Получить список всех психологов с пагинацией"""
    logger.info(f"Fetching psychologists: skip={skip}, take={take}")
    psychologists = await srv_get_psychologists(skip=skip, take=take)
    
    logger.info(f"Retrieved {len(psychologists)} psychologists")
    return [PsychologistResponse.from_orm_psychologist(p) for p in psychologists]


@router.post(
    "/",
    responses=error_responses(400, 401, 403, 404, 500),
    response_model=PsychologistResponse,
    status_code=HTTP_201_CREATED,
    summary="Создать профиль психолога",
    description=(
        "Создаёт профиль психолога для указанного пользователя. Доступно пользователю с правом "
        "управления психологами либо психологу, создающему собственный профиль."
    ),
)
async def create_psychologist_endpoint(
    data: PsychologistCreateRequest,
    current_user: User = Depends(get_current_user),
) -> PsychologistResponse:
    is_own_profile = data.user_id == current_user.id and any(
        role.code == RoleCode.PSYCHOLOGIST for role in current_user.roles
    )
    if not is_own_profile and not await user_has_permission(
        current_user.id, PermissionCode.PSYCHOLOGISTS_MANAGE
    ):
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=f"Недостаточно прав: требуется {PermissionCode.PSYCHOLOGISTS_MANAGE.value}",
        )

    try:
        psychologist_data = data.model_dump(exclude={"user_id"})
        psychologist = await create_psychologist(data.user_id, psychologist_data)
        logger.info(f"Psychologist created: {psychologist.id} for user {data.user_id}")
        return PsychologistResponse.from_orm_psychologist(psychologist)
    
    except UserNotFoundForPsychologistException as e:
        logger.error(f"User not found: {data.user_id}")
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(e))
    
    except PsychologistRoleNotFoundException as e:
        logger.error("Psychologist role not found in database")
        raise HTTPException(status_code=HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    
    except PsychologistAlreadyExistsException as e:
        logger.warning(f"Psychologist already exists for user: {data.user_id}")
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))


@router.delete(
    "/{psychologist_id}",
    responses=error_responses(401, 403, 404, 409),
    summary="Удалить профиль психолога",
    description=(
        "Удаляет профиль психолога по его идентификатору. Требуется право управления психологами. "
        "При наличии связанных записей на приём возвращает 409."
    ),
)
@require_permission(PermissionCode.PSYCHOLOGISTS_MANAGE)
async def delete_psychologist_endpoint(
    psychologist_id: UUID,
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    try:
        deleted = await delete_psychologist(psychologist_id)
    except PsychologistHasAppointmentsException as error:
        raise HTTPException(status_code=HTTP_409_CONFLICT, detail=str(error)) from error
    if not deleted:
        logger.warning(f"Psychologist not found for deletion: {psychologist_id}")
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Psychologist not found")
    
    logger.info(f"Psychologist deleted: {psychologist_id}")
    return {"message": "Psychologist successfully deleted"}


@router.get(
    "/{id}/schedule",
    response_model=PsychologistScheduleResponse,
    summary="Доступные временные слоты психолога",
    description=(
        "Возвращает варианты времени консультации на указанную дату или на ближайшие три дня, "
        "начиная с завтра. Можно выбрать длительность 60 или 90 минут; авторизация не требуется."
    ),
)
async def get_psychologist_schedule(
        id: UUID,
        date: Optional[str] = Query(None, description="Фильтр по дате (YYYY-MM-DD)"),
        duration: Optional[int] = Query(None, description="Длительность (60 или 90)")
) -> PsychologistScheduleResponse:
    # Проверка duration
    if duration is not None and duration not in (60, 90):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"errors": {"duration": "Duration must be either 60 or 90 minutes"}}
        )

    # Валидация даты (если передана)
    target_date = None
    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"errors": {"date": "Invalid date format. Expected YYYY-MM-DD"}}
            )

    # Ищем психолога в базе
    async with get_async_db() as session:
        psychologist = await session.get(Psychologist, id)
        if not psychologist:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Психолог не найден")

        # Достаем уже занятые записи этого психолога (чтобы не предлагать занятое время)
        stmt = select(Appointment).where(
            Appointment.psychologist_id == id,
            Appointment.status == AppointmentStatus.awaiting
        )
        result = await session.execute(stmt)
        booked_appointments = result.scalars().all()
        # Собираем занятые даты и часы
        booked_times = {app.scheduled_time for app in booked_appointments if app.scheduled_time}

    days_to_generate = [target_date] if target_date else [
        date_type.today() + timedelta(days=i) for i in range(1, 4)
    ]

    work_hours = [10, 12, 14, 16]
    durations_to_generate = [duration] if duration else [60, 90]

    available_slots = []

    for d in days_to_generate:
        for hour in work_hours:
            for dur in durations_to_generate:
                tz = timezone(timedelta(hours=3))
                slot_time = datetime.combine(d, time(hour, 0), tzinfo=tz)

                # Если это время уже забронировано — пропускаем слот
                if slot_time in booked_times:
                    continue

                # Чередуем очные и онлайн слоты
                is_offline = (hour % 4 == 0)  # 12:00 и 16:00 очно, остальные онлайн
                format_type = "очно" if is_offline else "онлайн"

                address = psychologist.office if is_offline else None

                available_slots.append(
                    ScheduleSlot(
                        datetime=slot_time.isoformat(),
                        duration=dur,
                        format=format_type,
                        address=address,
                        price=3000  # Стандартная стоимость сессии
                    )
                )

    return PsychologistScheduleResponse(available_slots=available_slots)

