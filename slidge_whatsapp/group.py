from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from slidge.core.mixins import PresenceMixin
from slidge.room import LegacyBookmarks, LegacyParticipant, LegacyRoom, RoomType
from slidge.util import batch_set_attributes
from slidge.util.types import (
    Hat,
    HoleBound,
    MucAffiliation,
    RoomMessageProtocol,
    XMPPMessageProtocol,
)
from slixmpp.exceptions import XMPPError
from typing_extensions import TypedDict

from .contact import Contact
from .generated import go, whatsapp
from .mixins import AvatarMixin, RecipientMixin, strip_quote_prefix

if TYPE_CHECKING:
    from .session import Session


_last_seen = cast(property, PresenceMixin.last_seen)  # ty:ignore


class Participant(LegacyParticipant[Contact]):
    _room: Room
    _session: Session  # ty: ignore[incompatible-mutable-override]

    @_last_seen.setter
    def last_seen(self, last_seen: datetime | None) -> None:
        if self.is_user:
            return
        if self.contact is None:
            _last_seen.__set__(self, last_seen)
        else:
            self.contact.last_seen = last_seen

    @batch_set_attributes
    def update_whatsapp_info(self, data: whatsapp.GroupParticipant) -> None:
        if data.Affiliation == whatsapp.GroupAffiliationAdmin:
            # Only owners can change the group name according to
            # XEP-0045, so we make all "WA admins" "XMPP owners"
            self.affiliation = "owner"
            self.role = "moderator"
        elif data.Affiliation == whatsapp.GroupAffiliationOwner:
            # The WA owner is in fact the person who created the room
            self.set_hats(
                [Hat("https://slidge.im/hats/slidge-whatsapp/owner", "Owner")]
            )
            self.affiliation = "owner"
            self.role = "moderator"
        else:
            self.affiliation = "member"
            self.role = "participant"

    @property
    def lid(self) -> str:
        return self.occupant_id.removesuffix("@lid")

    async def on_set_affiliation(
        self,
        affiliation: MucAffiliation,
        reason: str | None,
        nickname: str | None,
    ) -> None:
        if self.contact is None:
            raise XMPPError(
                "bad-request", "cannot set affiliation, no contact for participant"
            )
        if affiliation == "member":
            participant = self._room.participants.get_by_contact(self.contact)
            if participant is None or participant.affiliation in ("outcast", "none"):
                action = whatsapp.GroupParticipantActionAdd
            elif participant.affiliation == "member":
                return
            else:
                action = whatsapp.GroupParticipantActionDemote
        elif affiliation in ("admin", "owner"):
            action = whatsapp.GroupParticipantActionPromote
        elif affiliation == "outcast" or affiliation == "none":
            action = whatsapp.GroupParticipantActionRemove
        else:
            raise XMPPError(
                "bad-request",
                f"You can't make a participant '{affiliation}' in WhatsApp",
            )
        self._session.whatsapp.UpdateGroupParticipants(
            self.contact.legacy_id,
            whatsapp.Slice_whatsapp_GroupParticipant(  # type:ignore[no-untyped-call]
                [
                    whatsapp.GroupParticipant(  # type:ignore[no-untyped-call]
                        Actor=whatsapp.Actor(JID=self.contact.legacy_id),  # type:ignore[no-untyped-call]
                        Action=action,
                    )
                ]
            ),
        )


class _RoomAttr(TypedDict, total=True, closed=True):
    history_requested: bool


# soon recognized by mypy? https://github.com/python/mypy/issues/18176
class Room(  # ty:ignore
    RecipientMixin,
    AvatarMixin,
    LegacyRoom[Participant, _RoomAttr],  # type:ignore[type-var]
):
    _session: Session  # ty: ignore[incompatible-mutable-override]

    HAS_DESCRIPTION = False
    REACTIONS_SINGLE_EMOJI = True
    _ALL_INFO_FILLED_ON_STARTUP = True

    @property
    def history_requested(self) -> bool:
        return self.extra_attributes.get("history_requested", False)

    @history_requested.setter
    def history_requested(self, flag: bool) -> None:
        self.extra_attributes["history_requested"] = flag

    async def backfill(
        self,
        after: HoleBound | None = None,
        before: HoleBound | None = None,
    ) -> None:
        """
        Request history for messages older than the oldest message given by ID and date.
        """

        if before is None:
            return
            # WhatsApp requires a full reference to the last seen message in performing on-demand sync.

        if self.history_requested:
            return
            # With whatsmeow, we don't have to fill holes due to slidge downtime: we receive missed messages
            # on startup, as long as we have not been logged out by WhatsApp

        assert isinstance(before.id, str)
        oldest_message = whatsapp.Message(  # type:ignore[no-untyped-call]
            ID=before.id,
            Actor=await self.get_wa_actor(before.id),
            Timestamp=int(before.timestamp.timestamp()),
        )
        self._session.whatsapp.RequestMessageHistory(self.legacy_id, oldest_message)  # type:ignore[no-untyped-call]
        self.history_requested = True

    def is_sent_by_user(self, legacy_msg_id: str) -> bool:
        """
        Whether the archived message was sent by the gateway user, i.e. our own
        WhatsApp account, as opposed to another group participant.
        """
        for message in self.get_archived_messages(legacy_msg_id):
            return message.from_user
        return False

    def get_sender_lid(self, legacy_msg_id: str) -> str:
        for message in self.get_archived_messages(legacy_msg_id):
            break
        else:
            raise XMPPError(
                "internal-server-error", f"Message {legacy_msg_id} is not in archive"
            )
        if not message.author_jid_localpart:
            raise XMPPError(
                "internal-server-error",
                f"Cannot reply to anonymous participant? {message.author_resource!r}",
            )
        _, legacy_id = self.xmpp.localpart_to_legacy_id(message.author_jid_localpart)
        contact = self._session.contacts.get(legacy_id)
        if contact is None:
            raise XMPPError("internal-server-error", f"No contact? {legacy_id!r}")
        if contact.lid is None:
            raise XMPPError("internal-server-error", f"No LID? {legacy_id!r}")
        return contact.lid

    async def update_whatsapp_info(self, info: whatsapp.Group) -> None:
        """
        Set MUC information based on WhatsApp group information, which may or may not be partial in
        case of updates to existing MUCs.
        """
        self.type = RoomType.GROUP
        if info.Nickname:
            self.user_nick = info.Nickname
        if info.Name:
            self.name = info.Name
        if info.Subject.Subject:
            self.subject = info.Subject.Subject
            if info.Subject.SetAt:
                set_at = datetime.fromtimestamp(info.Subject.SetAt, tz=UTC)
                self.subject_date = set_at
            if info.Subject.SetBy and info.Subject.SetBy.JID:
                self.subject_setter = await self.get_participant_by_actor(
                    info.Subject.SetBy
                )

        self.update_whatsapp_avatar()
        self.n_participants = len(info.Participants)
        for wa_part in info.Participants:
            assert isinstance(wa_part, whatsapp.GroupParticipant)
            participant = await self.get_participant_by_actor(
                wa_part.Actor,
                wa_part.Nickname,
                create=wa_part.Action != whatsapp.GroupParticipantActionRemove,
            )
            if participant is None:
                continue
            if wa_part.Action == whatsapp.GroupParticipantActionRemove:
                self.remove_participant(participant)
            else:
                participant.update_whatsapp_info(wa_part)

    async def replace_mentions(self, text: str) -> str:
        # TODO: ideally, we shouldn't parse the text looking for mentions of any participant
        #       here, but instead rely on the explicit mentions of whatsapp.Message.MentionJIDs
        mapping: dict[str, str] = {}
        async for p in self.get_participants():
            if p.contact is not None:
                mapping[p.contact.phone] = p.nickname
            mapping[p.lid] = p.nickname
        if self._session.user_phone:
            mapping[self._session.user_phone.removeprefix("+")] = self.user_nick

        return replace_whatsapp_mentions(text, mapping=mapping)

    async def on_avatar(self, data: bytes | None, mime: str | None) -> None:
        self._session.whatsapp.SetAvatar(
            self.legacy_id,
            go.Slice_byte.from_bytes(data) if data else go.Slice_byte(),  # type:ignore[no-untyped-call]
        )

    async def on_set_config(
        self,
        name: str | None,
        description: str | None,
    ) -> None:
        # there are no group descriptions in WA, but topics=subjects
        if self.name != name:
            self._session.whatsapp.SetGroupName(self.legacy_id, name)  # type:ignore[no-untyped-call]

    async def on_set_subject(self, subject: str) -> None:
        if self.subject != subject:
            self._session.whatsapp.SetGroupTopic(self.legacy_id, subject)  # type:ignore[no-untyped-call]

    async def on_moderate(self, legacy_msg_id: str, reason: str | None) -> None:
        message = whatsapp.Message(  # type:ignore[no-untyped-call]
            Kind=whatsapp.MessageRevoke,
            ID=legacy_msg_id,
            Chat=self.get_wa_chat(),
            OriginActor=await self.get_wa_actor(legacy_msg_id),
        )
        self._session.whatsapp.SendMessage(message)  # type:ignore[no-untyped-call]
        # Apparently, no revoke event is received by whatsmeow after sending
        # the revoke message, so we need to "echo" it here.
        part = self.participants.get_user()
        part.moderate(legacy_msg_id)

    async def on_leave_group(self, legacy_muc_id: str) -> None:
        """
        Removes own user from given WhatsApp group.
        """
        self._session.whatsapp.LeaveGroup(legacy_muc_id)  # type:ignore[no-untyped-call]

    def get_wa_chat(self) -> whatsapp.Chat:
        return whatsapp.Chat(JID=self.legacy_id, IsGroup=True)  # type:ignore[no-untyped-call]

    async def get_participant_by_actor(
        self, actor: whatsapp.Actor, nickname: str = "", create: bool = True
    ) -> Participant | None:
        legacy_id = actor.JID or actor.LID
        if legacy_id:
            return await self.participants.get_or_create_by_legacy_id(legacy_id)
        else:
            return self.participants.get_or_create(nick=nickname)

    async def get_wa_actor(self, legacy_msg_id: str) -> whatsapp.Actor:
        lid = self.get_sender_lid(legacy_msg_id)
        jid = ""
        return whatsapp.Actor(  # type:ignore[no-untyped-call]
            JID=jid,
            LID=lid or "",
            # Not message_is_carbon(): in groups it is true for every archived
            # message, which marks other participants' messages as our own.
            IsMe=self.is_sent_by_user(legacy_msg_id),
        )

    def _set_reply_to(
        self,
        xmpp_msg: XMPPMessageProtocol[Participant],
        wa_msg: whatsapp.Message,
    ) -> None:
        xmpp_msg = cast(RoomMessageProtocol[Participant], xmpp_msg)

        wa_msg.OriginActor.GroupJID = self.legacy_id

        if not xmpp_msg.reply:
            return

        wa_msg.ReplyID = xmpp_msg.reply.msg_id

        if xmpp_msg.reply.fallback:
            wa_msg.ReplyBody = strip_quote_prefix(xmpp_msg.reply.fallback)
            wa_msg.Body = wa_msg.Body.lstrip()

        if not xmpp_msg.reply.to:
            wa_msg.OriginActor.IsMe = False
            wa_msg.OriginActor.JID = self._session.contacts.user_legacy_id
            return

        wa_msg.OriginActor.IsMe = xmpp_msg.reply.to.is_user
        wa_msg.OriginActor.GroupJID = self.legacy_id
        if xmpp_msg.reply.to.contact:
            wa_msg.OriginActor.JID = xmpp_msg.reply.to.contact.legacy_id
        if xmpp_msg.reply.to.occupant_id and xmpp_msg.reply.to.occupant_id.endswith(
            "@lid"
        ):
            wa_msg.OriginActor.LID = xmpp_msg.reply.to.occupant_id


class Bookmarks(LegacyBookmarks[Room]):
    _session: Session

    async def fill(self) -> AsyncIterator[Room]:
        groups = self._session.whatsapp.GetGroups()  # type:ignore[no-untyped-call]
        for group in groups:
            yield await self.by_wa_group(group)

    async def create(self, legacy_id: str, group: whatsapp.Group | None = None) -> Room:
        if group is None:
            for group in self._session.whatsapp.GetGroups():  # type:ignore[no-untyped-call]  # noqa
                if legacy_id == group.JID:
                    break
            else:
                raise XMPPError("item-not-found", f"Cannot find group {legacy_id}")
        room = self._create(legacy_id)
        await room.update_whatsapp_info(group)
        return room

    async def by_wa_group(self, group: whatsapp.Group) -> Room:
        room = await self.get_or_create(group.JID, group)
        await room.update_whatsapp_info(group)
        return room

    async def on_creation_request(
        self, name: str, legacy_ids: list[str], space_id: str | None, private: bool
    ) -> str:
        """
        Creates a WhatsApp group for the given human-readable name and participant list.
        """
        group = self._session.whatsapp.CreateGroup(
            name,
            go.Slice_string(legacy_ids),  # type:ignore[no-untyped-call]
        )
        muc = await self.get_or_create(group.JID)
        return muc.legacy_id


def replace_whatsapp_mentions(text: str, mapping: dict[str, str]) -> str:
    def match(m: re.Match[str]) -> str:
        group = m.group(0)
        return mapping.get(group.removeprefix("@"), group)

    return re.sub(r"@\d+", match, text)
