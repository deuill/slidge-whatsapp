from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from slidge.contact import LegacyContact, LegacyRoster
from slidge.util import batch_set_attributes
from slidge.util.types import XMPPMessageProtocol
from slixmpp.exceptions import XMPPError
from typing_extensions import TypedDict

from . import config
from .generated import whatsapp
from .mixins import AvatarMixin, RecipientMixin, strip_quote_prefix

if TYPE_CHECKING:
    from .group import Participant
    from .session import Session


class _Attr(TypedDict, total=True):
    lid: str | None


class Contact(AvatarMixin, RecipientMixin, LegacyContact[_Attr]):  # type:ignore[type-var]
    _session: Session

    CORRECTION = True
    REACTIONS_SINGLE_EMOJI = True

    @property
    def lid(self) -> str | None:
        return self.extra_attributes.get("lid")

    @lid.setter
    def lid(self, value: str | None) -> None:
        self.extra_attributes["lid"] = value

    @batch_set_attributes
    def update_presence(
        self, presence: whatsapp.PresenceKind, last_seen_timestamp: int
    ) -> None:
        self.last_seen = (
            datetime.fromtimestamp(last_seen_timestamp, tz=UTC)
            if last_seen_timestamp > 0
            else None
        )
        if presence == whatsapp.PresenceUnavailable:  # type:ignore[comparison-overlap]
            self.pshow = "away"
        else:
            self.pshow = "available"

    @batch_set_attributes
    def update_info(self, wa_contact: whatsapp.Contact) -> None:
        if whatsapp.IsAnonymousJID(self.legacy_id):  # type:ignore[no-untyped-call]
            raise XMPPError(
                "item-not-found", f"LIDs are not valid contact IDs: {self.legacy_id}"
            )
        # If we receive presences, the status will be updated accordingly. But presences do not
        # work reliably, and having contacts offline has annoying side effects, such as contacts not
        # appearing in the participant list of groups.

        self._session.log.debug(
            "User named %s, friend: %s", wa_contact.Name, wa_contact.IsFriend
        )
        self.name = wa_contact.Name
        self.is_friend = bool(
            wa_contact.IsFriend
            or self._session.preferences.get("roster_add_non_friends", True)
        )
        self.update_whatsapp_avatar()
        self.phones = [self.phone]
        if isinstance(wa_contact.Actor, whatsapp.Actor):
            self.lid = wa_contact.Actor.LID

    def get_wa_chat(self) -> whatsapp.Chat:
        return whatsapp.Chat(JID=self.legacy_id, IsGroup=False)  # type:ignore[no-untyped-call]

    async def get_wa_actor(self, legacy_msg_id: str) -> whatsapp.Actor:
        carbon = self._session.message_is_carbon(self, legacy_msg_id)
        return whatsapp.Actor(  # type:ignore[no-untyped-call]
            JID=self._session.contacts.user_legacy_id if carbon else self.legacy_id,
            IsMe=carbon,
        )

    @property
    def phone(self) -> str:
        return self.jid.local

    def _set_reply_to(
        self, xmpp_msg: XMPPMessageProtocol[Participant], wa_msg: whatsapp.Message
    ) -> None:
        if not xmpp_msg.reply:
            return

        wa_msg.ReplyID = xmpp_msg.reply.msg_id

        if xmpp_msg.reply.fallback:
            wa_msg.ReplyBody = strip_quote_prefix(xmpp_msg.reply.fallback)
            wa_msg.Body = wa_msg.Body.lstrip()

        if xmpp_msg.reply.to == "self":
            wa_msg.OriginActor.IsMe = True
            wa_msg.OriginActor.JID = self._session.contacts.user_legacy_id
            return

        wa_msg.OriginActor.JID = self.legacy_id


class Roster(LegacyRoster[Contact]):
    _session: Session

    async def fill(self) -> AsyncIterator[Contact]:
        """
        Retrieve contacts from remote WhatsApp service, subscribing to their presence and adding to
        local roster.
        """
        wa_contacts = self._session.whatsapp.GetContacts(  # type:ignore[no-untyped-call]
            refresh=config.ALWAYS_SYNC_ROSTER
        )
        for wa_contact in wa_contacts:
            contact = await self.by_wa_contact(wa_contact)
            if contact is not None:
                yield contact
        self._session.whatsapp.SubscribeToPresences()  # type:ignore[no-untyped-call]

    async def by_wa_contact(self, wa_contact: whatsapp.Contact) -> Contact | None:
        """
        Adds a WhatsApp contact to local roster, filling all required and optional information.
        """
        legacy_id = wa_contact.Actor.JID or wa_contact.Actor.LID
        if legacy_id is None:
            self.log.warning("Neither JID nor LID? %r", wa_contact)
            return None
        contact = await self.get_or_create(legacy_id, wa_contact)
        contact.update_info(wa_contact)
        return contact

    async def create(
        self, legacy_id: str, wa_contact: whatsapp.Contact | None = None
    ) -> Contact:
        if re.match(rf"\d+@{whatsapp.DefaultUserServer}", legacy_id):
            contact = self._create(legacy_id)
        else:
            raise XMPPError(
                "internal-server-error",
                f"This does not like a valid whatsapp adress: {legacy_id!r}",
            )
        if wa_contact is not None:
            contact.update_info(wa_contact)
        return contact
