#ЫЫЫЫ
from psychohelp.models.appointments import (
    Appointment,
    AppointmentType,
    AppointmentStatus,
)
from sqlalchemy.orm import selectinload

from psychohelp.models.psychologists import Psychologist
from psychohelp.models.psychologist_statuses import PsychologistStatus, PsychologistStatusType
from psychohelp.models.appointment_reschedule_requests import (
    AppointmentRescheduleRequest,
    AppointmentRescheduleStatus,
)
from psychohelp.models.users import User
from psychohelp.config.config import get_async_db
from psychohelp.services.appointments import exceptions as exc

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.future import select

from uuid import UUID
from datetime import datetime, timezone


def _ensure_appointment_reassignable(appointment: Appointment) -> None:
    if appointment.status != AppointmentStatus.awaiting:
        raise ValueError("Нельзя переназначить завершенную или отмененную запись")
    scheduled_time = appointment.scheduled_time
    scheduled_time = (
        scheduled_time.astimezone(timezone.utc)
        if scheduled_time.tzinfo
        else scheduled_time.replace(tzinfo=timezone.utc)
    )
    if scheduled_time <= datetime.now(timezone.utc):
        raise ValueError("Нельзя переназначить запись, время которой уже наступило")


async def get_appointment_by_id(
    appointment_id: UUID, user_id: UUID, *, view_all: bool = False,
) -> Appointment | None:
    """Получить запись по ID, ограничивая доступ участниками приёма по умолчанию."""
    async with get_async_db() as session:
        query = select(Appointment).options(
            selectinload(Appointment.patient),
            selectinload(Appointment.psychologist).selectinload(Psychologist.user)
        ).where(Appointment.id == appointment_id)
        if not view_all:
            query = query.where(
                (Appointment.patient_id == user_id) |
                Appointment.psychologist.has(Psychologist.user_id == user_id)
            )

        result = await session.execute(query)
        return result.scalar_one_or_none()


async def mark_appointment_no_shows(day_start: datetime, now: datetime) -> None:
    async with get_async_db() as session:
        # Запросы переноса блокируются после встреч, как и при ручном переносе.
        expired_appointments = (
            update(Appointment)
            .where(
                Appointment.status == AppointmentStatus.awaiting,
                Appointment.scheduled_time < day_start,
            )
            .values(status=AppointmentStatus.no_show, last_change_time=now)
            .returning(Appointment.id)
            .cte("expired_appointments")
        )
        await session.execute(
            update(AppointmentRescheduleRequest)
            .where(
                AppointmentRescheduleRequest.appointment_id.in_(select(expired_appointments.c.id)),
                AppointmentRescheduleRequest.status == AppointmentRescheduleStatus.pending,
            )
            .values(
                status=AppointmentRescheduleStatus.rejected,
                rejection_comment="День записи завершился",
                responded_at=now,
            )
        )
        await session.commit()


async def is_appointment_slot_available(
    psychologist_id: UUID,
    scheduled_time: datetime,
    exclude_appointment_id: UUID | None = None,
) -> bool:
    async with get_async_db() as session:
        query = select(Appointment.id).where(
            Appointment.psychologist_id == psychologist_id,
            Appointment.scheduled_time == scheduled_time,
            Appointment.status == AppointmentStatus.awaiting,
        )
        if exclude_appointment_id is not None:
            query = query.where(Appointment.id != exclude_appointment_id)

        result = await session.execute(query)
        return result.scalar_one_or_none() is None


async def update_emergency_contact(
    appointment_id: UUID, user_id: UUID, emergency_contact: str | None,
) -> Appointment:
    async with get_async_db() as session:
        result = await session.execute(
            select(Appointment)
            .options(
                selectinload(Appointment.patient),
                selectinload(Appointment.psychologist).selectinload(Psychologist.user),
            )
            .where(Appointment.id == appointment_id)
            .with_for_update()
        )
        appointment = result.scalar_one_or_none()
        if appointment is None or (
            appointment.patient_id != user_id
            and appointment.psychologist.user_id != user_id
        ):
            raise exc.AppointmentNotFoundException(appointment_id)
        if appointment.status != AppointmentStatus.awaiting:
            raise exc.AppointmentNotActiveException(appointment_id)

        appointment.emergency_contact = emergency_contact
        appointment.last_change_time = datetime.now(timezone.utc)
        await session.commit()
        return appointment


async def create_appointment(
    patient_id: UUID,
    psychologist_id: UUID,
    type: AppointmentType,
    duration: int,
    reason: str | None,
    status: AppointmentStatus,
    scheduled_time: datetime,
    remind_time: datetime | None,
    last_change_time: datetime,
    venue: str,
    comment: str | None = None,
) -> Appointment:
    async with get_async_db() as session:
        new_appointment = Appointment(
            patient_id=patient_id,
            psychologist_id=psychologist_id,
            type=type,
            duration=duration,
            reason=reason,
            status=status,
            scheduled_time=scheduled_time,
            remind_time=remind_time,
            last_change_time=last_change_time,
            venue=venue,
            comment=comment,
        )

        try:
            session.add(new_appointment)
            await session.commit()
            await session.refresh(new_appointment)
        except IntegrityError:
            await session.rollback()
            raise

        return new_appointment


async def cancel_appointment_by_id(
    appointment_id: UUID,
    current_user_id: UUID,
    cancel_reason: str,
    is_emergency: bool = False,
) -> Appointment:
    async with get_async_db() as session:
        # Благодаря selectinload(Appointment.psychologist) у нас есть доступ к объекту психолога
        query = select(Appointment).options(
            selectinload(Appointment.patient),
            selectinload(Appointment.psychologist).selectinload(Psychologist.user)
        ).filter(Appointment.id == appointment_id).with_for_update()
        
        result = await session.execute(query)
        appointment = result.scalar_one_or_none()

        if appointment is None:
            raise ValueError("Встреча не найдена")

        is_patient = appointment.patient_id == current_user_id
        is_psychologist = appointment.psychologist.user_id == current_user_id

        if not is_patient and not is_psychologist:
            raise PermissionError("Только пациент или назначенный психолог может отменить запись")

        if is_psychologist and not is_emergency:
            raise PermissionError("Психолог может отменить запись только при ЧС")

        if appointment.status != AppointmentStatus.awaiting:
            raise ValueError("Отменить можно только ожидающую запись")

        appointment.status = AppointmentStatus.cancelled
        appointment.cancel_reason = cancel_reason
        appointment.cancelled_by = "patient" if is_patient else "psychologist"
        appointment.emergency_cancellation = is_psychologist
        appointment.last_change_time = datetime.now(timezone.utc)

        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise

        return appointment


async def get_appointments_by_user_id(
    user_id: UUID, skip: int = 0, take: int = 100
) -> list[Appointment]:
    return await _get_appointment_page(skip, take, user_id=user_id)


async def get_all_appointments(skip: int = 0, take: int = 100) -> list[Appointment]:
    return await _get_appointment_page(skip, take)


async def _get_appointment_page(
    skip: int, take: int, *, user_id: UUID | None = None,
) -> list[Appointment]:
    query = select(Appointment).options(
        selectinload(Appointment.patient),
        selectinload(Appointment.psychologist).selectinload(Psychologist.user),
    )
    if user_id is not None:
        query = query.where(
            (Appointment.patient_id == user_id)
            | Appointment.psychologist.has(Psychologist.user_id == user_id)
        )
    query = (
        query.order_by(Appointment.scheduled_time.desc(), Appointment.id.desc())
        .offset(skip)
        .limit(take)
    )

    async with get_async_db() as session:
        result = await session.execute(query)
        return list(result.scalars().all())


async def reopen_appointment(
    appointment_id: UUID, user_id: UUID, scheduled_time: datetime, *, is_admin: bool,
) -> Appointment:
    async with get_async_db() as session:
        async with session.begin():
            appointment = await session.scalar(
                select(Appointment)
                .options(
                    selectinload(Appointment.patient),
                    selectinload(Appointment.psychologist).selectinload(Psychologist.user),
                )
                .where(Appointment.id == appointment_id)
                .with_for_update()
            )
            if appointment is None:
                raise exc.AppointmentNotFoundException(appointment_id)
            if not is_admin and appointment.psychologist.user_id != user_id:
                raise PermissionError("Переоткрыть запись может назначенный психолог или администратор")
            if appointment.status != AppointmentStatus.no_show:
                raise exc.AppointmentNotNoShowException()

            now = datetime.now(timezone.utc)
            if scheduled_time <= now:
                raise exc.InvalidScheduledTimeException(scheduled_time)

            unavailable = select(PsychologistStatus.id).where(
                PsychologistStatus.pid == appointment.psychologist.user_id,
                PsychologistStatus.start_date <= scheduled_time,
                PsychologistStatus.end_date >= scheduled_time,
            ).exists()
            if await session.scalar(select(unavailable)):
                raise exc.PsychologistUnavailableException(appointment.psychologist_id, scheduled_time)

            # Уникальный индекс активных записей защищает слот при конкурентном бронировании.
            appointment.status = AppointmentStatus.awaiting
            appointment.scheduled_time = scheduled_time
            appointment.remind_time = None
            appointment.last_change_time = now
        return appointment


async def reassign_appointment_to_psychologist(
    appointment_id: UUID,
    psychologist_user_id: UUID,
) -> Appointment:
    """Атомарно сменить психолога записи и закрыть ожидающие запросы переноса."""
    async with get_async_db() as session:
        async with session.begin():
            appointment_result = await session.execute(
                select(Appointment)
                .options(
                    selectinload(Appointment.patient),
                    selectinload(Appointment.psychologist).selectinload(Psychologist.user),
                )
                .where(Appointment.id == appointment_id)
                .with_for_update()
            )
            appointment = appointment_result.scalar_one_or_none()
            if appointment is None:
                raise exc.AppointmentNotFoundException(appointment_id)
            _ensure_appointment_reassignable(appointment)
            if appointment.patient_id == psychologist_user_id:
                raise exc.SelfAppointmentException()

            psychologist_result = await session.execute(
                select(Psychologist)
                .options(selectinload(Psychologist.user))
                .where(Psychologist.user_id == psychologist_user_id)
                .with_for_update()
            )
            psychologist = psychologist_result.scalar_one_or_none()
            if psychologist is None:
                raise PermissionError("Для переназначения необходим профиль психолога")
            if appointment.psychologist_id == psychologist.id:
                _ensure_appointment_reassignable(appointment)
                return appointment

            unavailable_result = await session.execute(
                select(PsychologistStatus)
                .where(
                    PsychologistStatus.pid == psychologist_user_id,
                    PsychologistStatus.status.in_(
                        (PsychologistStatusType.sick, PsychologistStatusType.vacation)
                    ),
                    PsychologistStatus.start_date <= appointment.scheduled_time,
                    PsychologistStatus.end_date >= appointment.scheduled_time,
                )
                .with_for_update()
            )
            if unavailable_result.scalars().first() is not None:
                raise exc.PsychologistUnavailableException(
                    psychologist.id, appointment.scheduled_time
                )

            # Блокировка профиля сериализует переназначения на одного психолога.
            # Другие встречи только читаем: их блокировка может вызвать дедлок
            # с переназначением, уже захватившим свою встречу и ожидающим профиль.
            busy_result = await session.execute(
                select(Appointment.id)
                .where(
                    Appointment.psychologist_id == psychologist.id,
                    Appointment.status == AppointmentStatus.awaiting,
                    Appointment.scheduled_time == appointment.scheduled_time,
                    Appointment.id != appointment_id,
                )
                .limit(1)
            )
            if busy_result.scalars().first() is not None:
                raise exc.PsychologistUnavailableException(
                    psychologist.id, appointment.scheduled_time
                )

            pending_result = await session.execute(
                select(AppointmentRescheduleRequest)
                .where(
                    AppointmentRescheduleRequest.appointment_id == appointment_id,
                    AppointmentRescheduleRequest.status == AppointmentRescheduleStatus.pending,
                )
                .with_for_update()
            )
            pending_requests = list(pending_result.scalars().all())

            # Ожидание блокировок могло занять время до начала встречи.
            _ensure_appointment_reassignable(appointment)
            now = datetime.now(timezone.utc)
            appointment.psychologist_id = psychologist.id
            appointment.psychologist = psychologist
            appointment.last_change_time = now
            for pending_request in pending_requests:
                pending_request.status = AppointmentRescheduleStatus.rejected
                pending_request.rejection_comment = "Запись переназначена другому психологу"
                pending_request.responded_at = now

            await session.flush()
            refreshed_result = await session.execute(
                select(Appointment)
                .options(
                    selectinload(Appointment.patient),
                    selectinload(Appointment.psychologist).selectinload(Psychologist.user),
                )
                .where(Appointment.id == appointment_id)
                .execution_options(populate_existing=True)
            )
            return refreshed_result.scalar_one()


async def complete_appointment_by_psychologist(
        appointment_id: UUID,
        psychologist_id: UUID,
        patient_comment: str | None = None,
        psychologist_comment: str | None = None) -> Appointment:
    async with get_async_db() as session:
        # Добавили selectinload для всех нужных связей
        query = select(Appointment).options(
            selectinload(Appointment.patient),
            selectinload(Appointment.psychologist).selectinload(Psychologist.user)
        ).filter(Appointment.id == appointment_id).with_for_update()
        
        result = await session.execute(query)
        appointment = result.scalar_one_or_none()

        if appointment is None:
            raise ValueError("Встреча не найдена")
        if appointment.psychologist.user_id != psychologist_id:
            raise PermissionError("Только назначенный психолог может завершить прием")
        if appointment.status != AppointmentStatus.awaiting:
            raise ValueError("Завершить можно только ожидающую запись")

        appointment.status = AppointmentStatus.done
        appointment.conclusion = patient_comment
        appointment.psychologist_comment = psychologist_comment
        appointment.last_change_time = datetime.now(timezone.utc)

        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise

        return appointment
