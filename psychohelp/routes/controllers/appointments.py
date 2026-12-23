from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
)
from pydantic import BaseModel

from starlette.status import (
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
)

from psychohelp.schemas.errors import error_responses
from psychohelp.config.logging import (
    get_logger,
)
from psychohelp.constants.rbac import (
    PermissionCode,
    RoleCode,
)
from psychohelp.dependencies.auth import (
    get_current_user,
)
from psychohelp.models.users import User
from psychohelp.schemas.appointments import (
    AppointmentBase,
    AppointmentCancelRequest,
    AppointmentCreateRequest,
    AppointmentDoneRequest,
    AppointmentEmergencyContactRequest,
    AppointmentReopenRequest,
    AppointmentRescheduleCancelRequest,
    AppointmentRescheduleRequestCreate,
    AppointmentRescheduleRequestResponse,
)
from psychohelp.services.appointments import (
    exceptions as exc,
)
from psychohelp.services.appointments.appointments import (
    cancel_appointment_by_member,
    cancel_appointment_reschedule,
    complete_appointment,
    confirm_appointment_reschedule,
    create_appointment as srv_create_appointment,
    get_all_appointments,
    get_appointment_by_id,
    get_appointment_reschedule_requests,
    get_appointments_by_user_id,
    reassign_appointment_to_self,
    reject_appointment_reschedule,
    reopen_appointment as srv_reopen_appointment,
    request_appointment_reschedule,
    update_emergency_contact,
)
from psychohelp.services.rbac import permissions
from psychohelp.services.rbac.permissions import (
    require_permission,
)


logger = get_logger(__name__)

router = APIRouter(
    prefix="/appointments",
    tags=["appointments"],
)


def _can_view_all_appointments(user: User) -> bool:
    return any(
        role.code in (RoleCode.PSYCHOLOGIST, RoleCode.ADMIN)
        for role in (user.roles or [])
    )


async def _appointment_view_all(user: User) -> bool:
    if _can_view_all_appointments(user):
        return True
    if not await permissions.user_has_permission(user.id, PermissionCode.APPOINTMENTS_VIEW_OWN):
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=f"Недостаточно прав: требуется {PermissionCode.APPOINTMENTS_VIEW_OWN.value}",
        )
    return False


@router.get(
    "/", responses=error_responses(401, 403),
    response_model=list[AppointmentBase],
    summary="Получить список записей на приём",
    description=(
        "Психологи и администраторы получают все записи независимо от user_id. "
        "Остальные пользователи получают только собственные записи и могут передать только свой user_id. "
        "Записи отсортированы от новых к старым. Параметры skip и take задают смещение и размер страницы."
    ),
)
async def get_appointments(
    user_id: UUID | None = None,
    current_user: User = Depends(get_current_user),
    skip: Annotated[int, Query(ge=0, description="Количество записей для пропуска")] = 0,
    take: Annotated[int, Query(gt=0, le=100, description="Количество записей для получения")] = 100,
) -> list[AppointmentBase]:
    """Возвращает страницу записей по убыванию времени приёма."""
    if _can_view_all_appointments(current_user):
        return await get_all_appointments(skip=skip, take=take)

    if user_id is not None and user_id != current_user.id:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=(
                "Недостаточно прав для просмотра "
                "записей другого пользователя"
            ),
        )

    return await get_appointments_by_user_id(
        current_user.id, skip=skip, take=take
    )


@router.post(
    "/create", responses=error_responses(400, 401, 403, 404, 409),
    response_model=AppointmentBase,
    status_code=HTTP_201_CREATED,
    summary="Создать запись на приём",
    description=(
        "Создаёт запись текущего пользователя на консультацию к психологу и возвращает её данные. "
        "Требуется право создания собственных записей; время приёма не может быть в прошлом. "
        "При попытке записаться к себе возвращается 403."
    ),
)
@require_permission(
    PermissionCode.APPOINTMENTS_CREATE_OWN
)
async def create_appointment(
    appointment: AppointmentCreateRequest,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentBase:
    try:
        created_appointment = await srv_create_appointment(
            patient_id=current_user.id,
            **appointment.model_dump(),
        )

        return created_appointment

    except exc.InvalidScheduledTimeException:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Время записи не может быть в прошлом"
            ),
        )

    except exc.InvalidRemindTimeException as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Некорректное время напоминания: "
                f"{e.reason}"
            ),
        )

    except exc.PatientNotFoundException:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Пациент не найден",
        )

    except exc.PsychologistNotFoundException:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Психолог не найден",
        )

    except exc.SelfAppointmentException as error:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(error),
        ) from error

    except exc.VenueRequiredException:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Необходимо указать место "
                "для онлайн встречи"
            ),
        )

    except exc.PsychologistUnavailableException as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Психолог в отпуске или на больничном "
                f"в указанное время: {e.scheduled_time}"
            ),
        )

    except exc.AppointmentSlotOccupiedException as e:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.get(
    "/{id}", responses=error_responses(401, 403, 404),
    response_model=AppointmentBase,
    summary="Получить запись на приём по ID",
    description=(
        "Возвращает данные записи на приём, включая пациента и психолога. Психологи и "
        "администраторы могут просматривать любые записи. Остальным пользователям доступны "
        "только собственные записи при наличии права их просмотра."
    ),
)
async def get_appointment(
    id: UUID,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentBase:
    view_all = await _appointment_view_all(current_user)
    appointment = await get_appointment_by_id(
        id,
        current_user.id,
        view_all=view_all,
    )

    if appointment is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Встреча не найдена",
        )

    return appointment


@router.patch(
    "/{id}/emergency-contact",
    response_model=AppointmentBase,
    summary="Изменить или очистить экстренный контакт",
    responses=error_responses(401, 404, 409),
    description=(
        "Изменяет экстренный контакт в записи со статусом awaiting. Доступно пациенту и "
        "назначенному психологу; null или пустая строка очищает контакт."
    ),
)
async def update_emergency_contact_endpoint(
    id: UUID,
    request: AppointmentEmergencyContactRequest,
    current_user: User = Depends(get_current_user),
) -> AppointmentBase:
    """Участники могут менять контакт в awaiting-записи; null очищает поле."""
    try:
        return await update_emergency_contact(id, current_user.id, request.emergency_contact)
    except exc.AppointmentNotFoundException:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Встреча не найдена")
    except exc.AppointmentNotActiveException as e:
        raise HTTPException(status_code=HTTP_409_CONFLICT, detail=str(e))

class MessageResponse(BaseModel):
    message: str


@router.put(
    "/{id}/cancel",
    responses=error_responses(400, 401, 403),
    response_model=MessageResponse,
    summary="Отменить запись на приём",
    description=(
        "Отменяет ожидающую запись на приём и сохраняет причину отмены. Требуется право отмены "
        "собственных записей. Пациент может отменить свою запись, а назначенный психолог "
        "может сделать это в экстренной ситуации с is_emergency=true."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_CANCEL_OWN)
async def cancel_appointment(
        id: UUID,
        request: AppointmentCancelRequest,
        current_user: User = Depends(get_current_user)
) -> MessageResponse:
    """Отменить запись на прием (для пациента)"""
    try:
        await cancel_appointment_by_member(
            id,
            current_user.id,
            request.cancel_reason,
            request.is_emergency,
        )
        logger.info(f"Appointment cancelled: {id} by user: {current_user.id}. Reason: {request.cancel_reason}")
        return MessageResponse(message="Запись успешно отменена")

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post(
    "/{id}/reopen", responses=error_responses(400, 401, 403, 404, 409),
    response_model=AppointmentBase,
    summary="Переоткрыть запись после неявки",
    description=(
        "Назначенный психолог или администратор может перевести запись из no_show в awaiting "
        "и назначить новое время в будущем. Прежнее напоминание очищается. "
        "Если время занято или психолог недоступен, возвращается 409."
    ),
)
async def reopen_appointment(
    id: UUID,
    request: AppointmentReopenRequest,
    current_user: User = Depends(get_current_user),
) -> AppointmentBase:
    roles = {role.code for role in (current_user.roles or [])}
    if not roles.intersection((RoleCode.PSYCHOLOGIST, RoleCode.ADMIN)):
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail="Переоткрыть запись может назначенный психолог или администратор",
        )

    try:
        return await srv_reopen_appointment(
            id, current_user.id, request.scheduled_time, is_admin=RoleCode.ADMIN in roles,
        )
    except exc.InvalidScheduledTimeException as error:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(error)) from error
    except exc.AppointmentNotFoundException as error:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (
        exc.AppointmentNotNoShowException,
        exc.AppointmentSlotOccupiedException,
        exc.PsychologistUnavailableException,
    ) as error:
        raise HTTPException(status_code=HTTP_409_CONFLICT, detail=str(error)) from error


@router.post(
    "/{id}/reassign", responses=error_responses(401, 403, 404, 409),
    response_model=AppointmentBase,
    summary="Переназначить запись на текущего психолога",
    description="Доступно любому психологу с профилем для записи в статусе awaiting "
    "со временем встречи строго в будущем. Если время уже наступило, возвращается 409. "
    "Если психолог является пациентом этой записи, возвращается 403. "
    "Если новый психолог в отпуске, на больничном или уже имеет ожидающую встречу "
    "на это время, возвращается 409 без изменения записи. "
    "Ожидающие запросы переноса отклоняются. "
    "Повторный запрос назначенного психолога возвращает текущую запись.",
)
async def reassign_appointment(
    id: UUID,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentBase:
    if not any(
        role.code == RoleCode.PSYCHOLOGIST
        for role in (current_user.roles or [])
    ):
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=(
                "Только психолог может "
                "переназначить запись на себя"
            ),
        )

    try:
        return await reassign_appointment_to_self(
            id,
            current_user.id,
        )

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except exc.AppointmentNotFoundException as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=str(e),
        )

    except exc.PsychologistUnavailableException as e:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=str(e),
        )


@router.get(
    "/{id}/reschedule-requests", responses=error_responses(401, 403, 404),
    response_model=list[
        AppointmentRescheduleRequestResponse
    ],
    summary="Получить историю запросов переноса",
    description=(
        "Возвращает запросы переноса указанной записи от новых к старым. Психологи и "
        "администраторы могут просматривать историю любых записей. Остальным пользователям "
        "доступна история только собственных записей при наличии права их просмотра."
    ),
)
async def get_reschedule_requests(
    id: UUID,
    current_user: User = Depends(
        get_current_user
    ),
) -> list[
    AppointmentRescheduleRequestResponse
]:
    view_all = await _appointment_view_all(current_user)
    try:
        return (
            await get_appointment_reschedule_requests(
                id,
                current_user.id,
                view_all=view_all,
            )
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=str(e),
        )


@router.post(
    "/{id}/reschedule-requests", responses=error_responses(400, 401, 403, 404, 409),
    response_model=(
        AppointmentRescheduleRequestResponse
    ),
    status_code=HTTP_201_CREATED,
    summary="Предложить перенос приёма",
    description=(
        "Создаёт запрос переноса с новым временем и дополнительными условиями, ожидающий "
        "подтверждения пациента. Доступно назначенному психологу с правом переноса записей."
    ),
)
@require_permission(
    PermissionCode.APPOINTMENTS_RESCHEDULE
)
async def request_reschedule(
    id: UUID,
    request: AppointmentRescheduleRequestCreate,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentRescheduleRequestResponse:
    try:
        return await request_appointment_reschedule(
            appointment_id=id,
            psychologist_user_id=(
                current_user.id
            ),
            scheduled_time=(
                request.scheduled_time
            ),
            remind_time=request.remind_time,
            venue=request.venue,
            comment=request.comment,
        )

    except exc.InvalidScheduledTimeException:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Время записи не может быть в прошлом"
            ),
        )

    except exc.InvalidRemindTimeException as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Некорректное время напоминания: "
                f"{e.reason}"
            ),
        )

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except exc.PsychologistNotFoundException as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    except exc.PsychologistUnavailableException:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=(
                "Вы находитесь в отпуске или "
                "на больничном в указанное время переноса"
            ),
        )

    except exc.AppointmentSlotOccupiedException as e:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=str(e),
        )


@router.post(
    "/reschedule-requests/{request_id}/confirm", responses=error_responses(400, 401, 403, 409),
    response_model=(
        AppointmentRescheduleRequestResponse
    ),
    summary="Подтвердить перенос приёма",
    description=(
        "Подтверждает ожидающий ответа запрос переноса и применяет новые условия к записи. "
        "Доступно пациенту этой записи с правом подтверждения собственных записей."
    ),
)
@require_permission(
    PermissionCode.APPOINTMENTS_CONFIRM_OWN
)
async def confirm_reschedule(
    request_id: UUID,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentRescheduleRequestResponse:
    try:
        return await confirm_appointment_reschedule(
            request_id,
            current_user.id,
        )

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except exc.AppointmentSlotOccupiedException as e:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post(
    "/reschedule-requests/{request_id}/cancel", responses=error_responses(400, 401, 403),
    response_model=(
        AppointmentRescheduleRequestResponse
    ),
    summary="Отклонить перенос и отменить приём",
    description=(
        "Отклоняет запрос переноса и отменяет связанную запись на приём, сохраняя причину из "
        "rejection_comment. Доступно пациенту с правом подтверждения собственных записей."
    ),
)
@require_permission(
    PermissionCode.APPOINTMENTS_CONFIRM_OWN
)
async def cancel_reschedule(
    request_id: UUID,
    request: AppointmentRescheduleCancelRequest,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentRescheduleRequestResponse:
    try:
        return await cancel_appointment_reschedule(
            request_id,
            current_user.id,
            request.rejection_comment,
        )

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post(
    "/reschedule-requests/{request_id}/reject", responses=error_responses(400, 401, 403),
    response_model=(
        AppointmentRescheduleRequestResponse
    ),
    deprecated=True,
    summary="Отклонить перенос и отменить приём (устаревший метод)",
    description=(
        "Устаревший вариант метода отмены: отклоняет перенос и отменяет связанную запись на "
        "приём. Используйте POST /appointments/reschedule-requests/{request_id}/cancel."
    ),
)
@require_permission(
    PermissionCode.APPOINTMENTS_CONFIRM_OWN
)
async def reject_reschedule(
    request_id: UUID,
    request: AppointmentRescheduleCancelRequest,
    current_user: User = Depends(
        get_current_user
    ),
) -> AppointmentRescheduleRequestResponse:
    try:
        return await reject_appointment_reschedule(
            request_id,
            current_user.id,
            request.rejection_comment,
        )

    except PermissionError as e:
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.put(
    "/{id}/done",
    responses=error_responses(400, 401, 403),
    response_model=MessageResponse,
    summary="Завершить прием и сохранить комментарии",
    description=(
        "Переводит ожидающую запись в статус done, сохраняет комментарий пациенту и внутренний "
        "комментарий психологам. Доступно только назначенному психологу."
    ),
)
async def complete_appointment_endpoint(
        id: UUID,
        request: AppointmentDoneRequest,
        current_user: User = Depends(get_current_user)
) -> MessageResponse:
    """
     Завершает запись на прием (переводит в статус Done).
     Доступно только психологу, который вел этот прием.
     Сохраняет комментарий пациенту и внутренний комментарий психологам.
     """
    try:
        await complete_appointment(
            id,
            current_user.id,
            request.patient_comment,
            request.psychologist_comment,
        )
        logger.info(f"Appointment completed: {id} by psychologist: {current_user.id}")
        return MessageResponse(message="Запись успешно завершена")

    except PermissionError as e:
        logger.warning(
            f"User {current_user.id} tried "
            f"to complete appointment {id}"
        )

        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
