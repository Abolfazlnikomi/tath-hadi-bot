from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, inspect
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class MeetingSection(Base):
    __tablename__ = "parent_meeting_sections"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(80), unique=True)


class ParentMeeting(Base):
    __tablename__ = "parent_meetings"
    id: Mapped[int] = mapped_column(primary_key=True)
    section_id: Mapped[int] = mapped_column(ForeignKey("parent_meeting_sections.id"), index=True)
    topic: Mapped[str] = mapped_column(String(200))
    location: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    photo_id: Mapped[str | None] = mapped_column(String(512))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ParentMeetingClass(Base):
    __tablename__ = "parent_meeting_classes"
    meeting_id: Mapped[int] = mapped_column(ForeignKey("parent_meetings.id"), primary_key=True)
    classroom_id: Mapped[int] = mapped_column(ForeignKey("classrooms.id"), primary_key=True)


class MentorMeeting(Base):
    __tablename__ = "mentor_meetings"
    meeting_id: Mapped[int] = mapped_column(ForeignKey("parent_meetings.id"), primary_key=True)


class MeetingStageFields:
    response: Mapped[str | None] = mapped_column(String(3))
    response_reason: Mapped[str | None] = mapped_column(String(600))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ParentMeetingStage(MeetingStageFields, Base):
    __tablename__ = "parent_meeting_stages"
    meeting_id: Mapped[int] = mapped_column(ForeignKey("parent_meetings.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    guardian_id: Mapped[int] = mapped_column(ForeignKey("guardian_accounts.user_id"), primary_key=True)
    stage: Mapped[str] = mapped_column(String(10), primary_key=True)


class MentorMeetingStage(MeetingStageFields, Base):
    __tablename__ = "mentor_meeting_stages"
    meeting_id: Mapped[int] = mapped_column(ForeignKey("parent_meetings.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    mentor_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    stage: Mapped[str] = mapped_column(String(10), primary_key=True)


def migrate_mentor_meeting_history(connection):
    table = MentorMeetingStage.__table__
    constraint = next((item for item in inspect(connection).get_foreign_keys(table.name)
                       if item["referred_table"] == "mentors"), None)
    if constraint is None:
        return
    if connection.dialect.name == "sqlite":
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
        connection.exec_driver_sql("ALTER TABLE mentor_meeting_stages RENAME TO mentor_meeting_stages_legacy")
        table.create(connection)
        columns = ", ".join(table.columns.keys())
        connection.exec_driver_sql(f"INSERT INTO mentor_meeting_stages ({columns}) "
                                   f"SELECT {columns} FROM mentor_meeting_stages_legacy")
        connection.exec_driver_sql("DROP TABLE mentor_meeting_stages_legacy")
    else:
        name = connection.dialect.identifier_preparer.quote_identifier(constraint["name"])
        connection.exec_driver_sql(f"ALTER TABLE mentor_meeting_stages DROP CONSTRAINT {name}")
