from fastapi import HTTPException, APIRouter, Response, Request, Depends
from pydantic import BaseModel
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from uuid import UUID
from psychohelp.config.logging import get_logger
from psychohelp.services.appointments.appointments import (
    get_appointment_by_id,
    create_appointment as srv_create_appointment,
    cancel_appointment_by_member,
    cancel_appointment_reschedule,
    confirm_appointment_reschedule,
    get_appointments_by_user_id,
    get_appointment_reschedule_requests,
    reject_appointment_reschedule,
    request_appointment_reschedule,
    update_emergency_contact,
)
from psychohelp.services.appointments import exceptions as exc
from psychohelp.schemas.appointments import (
    AppointmentBase,
    AppointmentCreateRequest,
    AppointmentCancelRequest,
    AppointmentDoneRequest,
    AppointmentEmergencyContactRequest,
    AppointmentRescheduleCancelRequest,
    AppointmentRescheduleRequestCreate,
    AppointmentRescheduleRequestResponse,
)
from psychohelp.services.rbac.permissions import require_permission
from psychohelp.constants.rbac import PermissionCode
from psychohelp.dependencies.auth import get_current_user, get_optional_user
from psychohelp.models.users import User
from psychohelp.services.appointments.appointments import complete_appointment

logger = get_logger(__name__)
router = APIRouter(prefix="/appointments", tags=["appointments"])


@router.get(
    "/",
    response_model=list[AppointmentBase],
    summary="Получить список записей на приём",
    description=(
        "Возвращает записи, в которых пользователь участвует как пациент или психолог. Без "
        "user_id используется текущий пользователь; для просмотра записей другого пользователя "
        "проверяется административный доступ."
    ),
)
async def get_appointments(
    user_id: UUID | None = None,
    current_user: User = Depends(get_optional_user)
) -> list[AppointmentBase]:
    """Получить список записей на прием"""
    if user_id is None:
        if current_user is None:
            logger.warning("Unauthorized appointments access attempt")
            raise HTTPException(
                HTTP_401_UNAUTHORIZED, detail="Пользователь не авторизован"
            )
        logger.info(f"Fetching appointments for current user: {current_user.id}")
        return await get_appointments_by_user_id(current_user.id)

    if current_user is None:
        logger.warning(f"Unauthorized access attempt to user {user_id} appointments")
        raise HTTPException(
            HTTP_401_UNAUTHORIZED, detail="Пользователь не авторизован"
        )
    
    if current_user.id != user_id and not getattr(current_user, 'is_admin', False):
        logger.warning(f"Access denied to user {user_id} appointments by user {current_user.id}")
        raise HTTPException(
            HTTP_403_FORBIDDEN, detail="Недостаточно прав для просмотра записей другого пользователя"
        )

    logger.info(f"Fetching appointments for user: {user_id}")
    return await get_appointments_by_user_id(user_id)


@router.post(
    "/create",
    response_model=AppointmentBase,
    status_code=HTTP_201_CREATED,
    summary="Создать запись на приём",
    description=(
        "Создаёт запись текущего пользователя на консультацию к психологу и возвращает её данные. "
        "Требуется право создания собственных записей; время приёма не может быть в прошлом."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_CREATE_OWN)
async def create_appointment(
    appointment: AppointmentCreateRequest,
    current_user: User = Depends(get_current_user)
) -> AppointmentBase:
    """Создать новую запись на прием к психологу"""
    try:
        if appointment.patient_id != current_user.id:
            raise HTTPException(
                status_code=HTTP_403_FORBIDDEN,
                detail="Вы можете создавать записи только для себя"
            )

        created_appointment = await srv_create_appointment(**appointment.model_dump())
        logger.info(f"Appointment created: {created_appointment.id} by user: {current_user.id}")
        return created_appointment
    
    except exc.InvalidScheduledTimeException as e:
        logger.error(f"Invalid scheduled time: {e.scheduled_time}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="Время записи не может быть в прошлом"
        )
    
    except exc.InvalidRemindTimeException as e:
        logger.error(f"Invalid remind time: {e.remind_time}, reason: {e.reason}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=f"Некорректное время напоминания: {e.reason}"
        )
    
    except exc.PatientNotFoundException as e:
        logger.error(f"Patient not found: {e.patient_id}")
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Пациент не найден"
        )

    except exc.ApplicationNotFoundException as e:
        logger.error(f"Application not found: {e.application_id}")
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Заявка не найдена"
        )

    except exc.PsychologistNotFoundException as e:
        logger.error(f"Psychologist not found: {e.psychologist_id}")
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Психолог не найден"
        )
    
    except exc.PsychologistNotFoundException as e:
        logger.error(f"User does not have psychologist role: {e.user_id}")
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Указанный пользователь не является психологом"
        )
    
    except exc.VenueRequiredException:
        logger.error("Venue required for online appointment")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="Необходимо указать место для онлайн встречи"
        )
    
    except exc.PsychologistUnavailableException as e:
        logger.error(f"Psychologist unavailable: {e.psychologist_id} at {e.scheduled_time}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=f"Психолог в отпуске или на больничном указанное время: {e.scheduled_time}"
        )
    
    # except Exception as e:
    #     logger.exception(f"Unexpected error during appointment creation: {str(e)}")
    #     raise HTTPException(
    #         status_code=HTTP_500_INTERNAL_SERVER_ERROR,
    #         detail="Не удалось создать запись на прием"
    #     )


@router.get(
    "/{id}",
    response_model=AppointmentBase,
    summary="Получить запись на приём по ID",
    description=(
        "Возвращает данные записи на приём, включая пациента и психолога. Доступна участнику "
        "приёма с правом просмотра собственных записей."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_VIEW_OWN)
async def get_appointment(
    id: UUID,
    current_user: User = Depends(get_current_user)
) -> AppointmentBase:
    """Получить информацию о конкретной записи"""
    appointment = await get_appointment_by_id(id, current_user.id)
    if appointment is None:
        logger.warning(f"Appointment not found or access denied: {id} for user: {current_user.id}")
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Встреча не найдена")
    
    logger.info(f"Appointment retrieved: {id} by user: {current_user.id}")
    return appointment


@router.patch(
    "/{id}/emergency-contact",
    response_model=AppointmentBase,
    summary="Изменить или очистить экстренный контакт",
    responses={
        401: {"description": "Пользователь не авторизован"},
        404: {"description": "Запись не найдена или недоступна пользователю"},
        409: {"description": "Запись завершена или отменена"},
    },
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
    response_model=MessageResponse,
    summary="Отменить запись на приём",
    description=(
        "Отменяет запись на приём и сохраняет причину отмены. Доступно пациенту или назначенному "
        "психологу с правом отмены собственных записей."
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
        await cancel_appointment_by_member(id, current_user.id, request.cancel_reason)
        logger.info(f"Appointment cancelled: {id} by user: {current_user.id}. Reason: {request.cancel_reason}")
        return MessageResponse(message="Запись успешно отменена")

    except ValueError as e:
        logger.error(f"Appointment cancellation failed: {str(e)}")
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))


@router.get(
    "/{id}/reschedule-requests",
    response_model=list[AppointmentRescheduleRequestResponse],
    summary="Получить историю запросов переноса",
    description=(
        "Возвращает запросы переноса указанной записи от новых к старым. Доступно участнику "
        "приёма с правом просмотра собственных записей."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_VIEW_OWN)
async def get_reschedule_requests(
    id: UUID,
    current_user: User = Depends(get_current_user),
) -> list[AppointmentRescheduleRequestResponse]:
    """Получить запросы переноса по записи"""
    try:
        return await get_appointment_reschedule_requests(id, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(e))


@router.post(
    "/{id}/reschedule-requests",
    response_model=AppointmentRescheduleRequestResponse,
    status_code=HTTP_201_CREATED,
    summary="Предложить перенос приёма",
    description=(
        "Создаёт запрос переноса с новым временем и дополнительными условиями, ожидающий "
        "подтверждения пациента. Доступно назначенному психологу с правом переноса записей."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_RESCHEDULE)
async def request_reschedule(
    id: UUID,
    request: AppointmentRescheduleRequestCreate,
    current_user: User = Depends(get_current_user),
) -> AppointmentRescheduleRequestResponse:
    """Запросить подтверждение переноса записи у пациента"""
    try:
        reschedule_request = await request_appointment_reschedule(
            appointment_id=id,
            psychologist_user_id=current_user.id,
            scheduled_time=request.scheduled_time,
            remind_time=request.remind_time,
            venue=request.venue,
            comment=request.comment,
        )
        logger.info(f"Appointment reschedule requested: {id} by psychologist: {current_user.id}")
        return reschedule_request
    except exc.InvalidScheduledTimeException:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="Время записи не может быть в прошлом",
        )
    except exc.InvalidRemindTimeException as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=f"Некорректное время напоминания: {e.reason}",
        )
    except PermissionError as e:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))
    except exc.PsychologistUnavailableException as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=f"Вы находитесь в отпуске или на больничном в указанное время переноса",
        )


@router.post(
    "/reschedule-requests/{request_id}/confirm",
    response_model=AppointmentRescheduleRequestResponse,
    summary="Подтвердить перенос приёма",
    description=(
        "Подтверждает ожидающий ответа запрос переноса и применяет новые условия к записи. "
        "Доступно пациенту этой записи с правом подтверждения собственных записей."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_CONFIRM_OWN)
async def confirm_reschedule(
    request_id: UUID,
    current_user: User = Depends(get_current_user),
) -> AppointmentRescheduleRequestResponse:
    """Подтвердить перенос записи пациентом"""
    try:
        reschedule_request = await confirm_appointment_reschedule(request_id, current_user.id)
        logger.info(f"Appointment reschedule confirmed: {request_id} by user: {current_user.id}")
        return reschedule_request
    except PermissionError as e:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))


@router.post(
    "/reschedule-requests/{request_id}/cancel",
    response_model=AppointmentRescheduleRequestResponse,
    summary="Отклонить перенос и отменить приём",
    description=(
        "Отклоняет запрос переноса и отменяет связанную запись на приём, сохраняя причину из "
        "rejection_comment. Доступно пациенту с правом подтверждения собственных записей."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_CONFIRM_OWN)
async def cancel_reschedule(
    request_id: UUID,
    request: AppointmentRescheduleCancelRequest,
    current_user: User = Depends(get_current_user),
) -> AppointmentRescheduleRequestResponse:
    """Отклонить перенос и отменить запись пациентом"""
    try:
        reschedule_request = await cancel_appointment_reschedule(
            request_id,
            current_user.id,
            request.rejection_comment,
        )
        logger.info(
            f"Appointment cancelled after reschedule rejection: {request_id} "
            f"by user: {current_user.id}"
        )
        return reschedule_request
    except PermissionError as e:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))


@router.post(
    "/reschedule-requests/{request_id}/reject",
    response_model=AppointmentRescheduleRequestResponse,
    deprecated=True,
    summary="Отклонить перенос и отменить приём (устаревший метод)",
    description=(
        "Устаревший вариант метода отмены: отклоняет перенос и отменяет связанную запись на "
        "приём. Используйте POST /appointments/reschedule-requests/{request_id}/cancel."
    ),
)
@require_permission(PermissionCode.APPOINTMENTS_CONFIRM_OWN)
async def reject_reschedule(
    request_id: UUID,
    request: AppointmentRescheduleCancelRequest,
    current_user: User = Depends(get_current_user),
) -> AppointmentRescheduleRequestResponse:
    """Совместимый alias: отклонить перенос и отменить запись пациентом"""
    try:
        reschedule_request = await reject_appointment_reschedule(
            request_id,
            current_user.id,
            request.rejection_comment,
        )
        logger.info(f"Appointment reschedule rejected: {request_id} by user: {current_user.id}")
        return reschedule_request
    except PermissionError as e:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))


@router.put(
    "/{id}/done",
    response_model=MessageResponse,
    summary="Завершить прием и сохранить комментарии",
    description=(
        "Переводит запись в статус done, сохраняет комментарий пациенту и внутренний комментарий "
        "психологам. Доступно только назначенному психологу; завершённую или отменённую запись "
        "завершить нельзя."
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
        # Ловим попытку чужого психолога закрыть заявку
        logger.warning(f"Security warning: User {current_user.id} tried to complete appointment {id}")
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(e))

    except ValueError as e:
        logger.error(f"Appointment completion failed: {str(e)}")
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e))
