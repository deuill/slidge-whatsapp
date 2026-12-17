from __future__ import annotations

import asyncio
import os
import warnings
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypedDict, cast
from urllib.parse import quote as url_quote

import sqlalchemy
from slidge import BaseSession
from slidge.command import FormField, SearchResult
from slidge.command.user import SyncContacts
from slidge.db.models import ArchivedMessage, GatewayUser
from slidge.space import LegacySpaceNodes
from slidge.util import is_valid_phone_number
from slidge.util.types import (
    Avatar,
    LegacyAttachment,
    MessageReference,
    PseudoPresenceShow,
    UserPreferences,
)
from slidge.util.types import LinkPreview as SlidgeLinkPreview
from slixmpp.exceptions import XMPPError
from slixmpp.types import ResourceDict

from .contact import Contact, Roster
from .generated import go, whatsapp
from .group import Bookmarks, Participant, Room

if TYPE_CHECKING:
    from .gateway import Gateway

MESSAGE_PAIR_SUCCESS = (
    "Pairing successful! You might need to repeat this process in the future if the"
    " Linked Device is re-registered from your main device."
)

MESSAGE_LOGGED_OUT = (
    "You have been logged out, please use the re-login adhoc command "
    "and re-scan the QR code on your main device."
)


Recipient = Contact | Room


class Preferences(UserPreferences, total=False, closed=True):
    enable_link_previews: bool
    roster_add_non_friends: bool


class ModuleData(TypedDict):
    device_id: str


class Session(
    BaseSession[Roster, Bookmarks, LegacySpaceNodes, ModuleData, Preferences]
):
    xmpp: Gateway

    def __init__(self, user: GatewayUser) -> None:
        super().__init__(user)
        self.sent_msg_date_store = AutoExpiryStore()
        try:
            device = whatsapp.LinkedDevice(ID=self.legacy_module_data["device_id"])  # type:ignore[no-untyped-call]
        except KeyError:
            device = whatsapp.LinkedDevice()  # type:ignore[no-untyped-call]
        self.__presence_status: str = ""
        self.user_phone: str | None = None
        self.whatsapp: whatsapp.Session = self.xmpp.whatsapp.NewSession(device)
        self.__handle_event = make_sync(self.handle_event, self.xmpp.loop)
        self.whatsapp.SetEventHandler(self.__handle_event)
        self.__reset_connected()

    async def login(self) -> str:
        """
        Initiate login process and connect session to WhatsApp. Depending on existing state, login
        might either return having initiated the Linked Device registration process in the background,
        or will re-connect to a previously existing Linked Device session.
        """
        self.__reset_connected()
        self.whatsapp.Login()  # type:ignore[no-untyped-call]
        return await self.__connected

    async def logout(self) -> None:
        """
        Disconnect the active WhatsApp session. This will not remove any local or remote state, and
        will thus allow previously authenticated sessions to re-authenticate without needing to pair.
        """
        self.whatsapp.Disconnect()  # type:ignore[no-untyped-call]
        self.logged = False

    async def handle_event(self, event_kind: int, ptr: int) -> None:
        """
        Handle incoming event, as propagated by the WhatsApp adapter. Typically, events carry all
        state required for processing by the Gateway itself, and will do minimal processing themselves.
        """
        if event_kind == whatsapp.EventUnknown:
            return
        if event_kind not in (
            whatsapp.EventQRCode,
            whatsapp.EventPairDeviceID,
            whatsapp.EventConnect,
            whatsapp.EventLoggedOut,
        ):
            await self.contacts.ready
            await self.rooms.ready
        event = whatsapp.EventPayload(handle=ptr)  # type:ignore[no-untyped-call]
        match event_kind:
            case whatsapp.EventQRCode:
                await self.on_wa_qr(event.QRCode)
            case whatsapp.EventConnect:
                await self.on_wa_connect(event.Connect)
            case whatsapp.EventPairDeviceID:
                await self.on_wa_pair(event.PairDeviceID)
            case whatsapp.EventLoggedOut:
                await self.on_wa_logged_out(event.LoggedOut)
            case whatsapp.EventContact:
                await self.on_wa_contact(event.Contact)
            case whatsapp.EventPresence:
                await self.on_wa_presence(event.Presence)
            case whatsapp.EventMessage:
                await self.on_wa_message(event.Message)
            case whatsapp.EventChatState:
                await self.on_wa_chat_state(event.ChatState)
            case whatsapp.EventReceipt:
                await self.on_wa_receipt(event.Receipt)
            case whatsapp.EventGroup:
                await self.on_wa_group(event.Group)
            case whatsapp.EventCall:
                await self.on_wa_call(event.Call)
            case whatsapp.EventAvatar:
                await self.on_wa_avatar(event.Avatar)
            case whatsapp.EventUnsupported:
                await self.on_wa_unsupported(event.Unsupported)
            case _:
                self.log.warning("No handler for event of kind %s", event_kind)

    async def on_wa_qr(self, qr: str) -> None:
        self.send_gateway_status("QR Scan Needed", show="dnd")
        await self.send_qr(qr)

    async def on_wa_pair(self, device_id: str) -> None:
        self.send_gateway_message(MESSAGE_PAIR_SUCCESS)
        self.legacy_module_data["device_id"] = device_id

    async def on_wa_connect(self, connect: whatsapp.Connect) -> None:
        # On re-pair, Session.login() is not called by slidge core, so the status message is
        # not updated.
        if self.__connected.done():
            if connect.Error != "":
                self.send_gateway_status("Connection error", show="dnd")
                self.send_gateway_message(connect.Error)
            else:
                self.send_gateway_status(
                    self.__get_connected_status_message(), show="chat"
                )
        elif connect.Error != "":
            self.xmpp.loop.call_soon_threadsafe(
                self.__connected.set_exception,
                XMPPError("internal-server-error", connect.Error),
            )
        else:
            self.contacts.user_legacy_id = connect.JID
            self.user_phone = "+" + connect.JID.split("@")[0]
            self.xmpp.loop.call_soon_threadsafe(
                self.__connected.set_result, self.__get_connected_status_message()
            )

    async def on_wa_logged_out(self, logged_out: whatsapp.LoggedOut) -> None:
        self.logged = False
        message = MESSAGE_LOGGED_OUT
        if logged_out.Reason:
            message += f"\nReason: {logged_out.Reason}"
        self.send_gateway_message(message)
        self.send_gateway_status("Logged out", show="away")
        for room in self.rooms:
            # When we are logged out, the initial history sync may not completely
            # cover the "hole" between logout and re-pair, so we want to request
            # more history.
            room.history_requested = False

    async def on_wa_contact(self, wa_contact: whatsapp.Contact) -> None:
        if wa_contact.Actor.JID:
            await self.contacts.by_wa_contact(wa_contact)

    async def on_wa_group(self, group: whatsapp.Group) -> None:
        await self.rooms.by_wa_group(group)

    async def on_wa_presence(self, presence: whatsapp.Presence) -> None:
        if not presence.Actor.IsMe and presence.Actor.JID:
            contact = await self.contacts.get_or_create(presence.Actor.JID)
            contact.update_presence(presence.Kind, presence.LastSeen)
        # TODO: LID participant presence update?

    async def on_wa_chat_state(self, state: whatsapp.ChatState) -> None:
        if not state.Chat.IsGroup and not state.Actor.JID:
            # For unknown/new contacts, we receive 1:1 *LID* chat states.
            # We currently have no way to map those, so let's ignore them.
            return

        contact, _room = await self.__get_contact_or_participant(
            state.Chat, state.Actor
        )
        if state.Kind == whatsapp.ChatStateComposing:
            contact.composing()
            contact.last_seen = datetime.now()
        elif state.Kind == whatsapp.ChatStatePaused:
            contact.paused()

    async def on_wa_receipt(self, receipt: whatsapp.Receipt) -> None:
        """
        Handle incoming delivered/read receipt, as propagated by the WhatsApp adapter.
        """
        try:
            contact, _room = await self.__get_contact_or_participant(
                receipt.Chat, receipt.Actor
            )
        except ValueError:
            self.log.warning("What do with this receipt? %s", receipt)
            return
        for message_id in receipt.MessageIDs:
            if receipt.Kind == whatsapp.ReceiptDelivered:
                contact.received(message_id)
            elif receipt.Kind == whatsapp.ReceiptRead:
                contact.displayed(legacy_msg_id=message_id, carbon=receipt.Actor.IsMe)
                contact.last_seen = datetime.now()

    async def on_wa_call(self, call: whatsapp.Call) -> None:
        if not call.Actor.JID:
            warnings.warn(f"Ignoring a call: {call}")
            return
        contact = await self.contacts.get_or_create(call.Actor.JID)
        text = f"from {_contact_label(contact)}"
        if call.State == whatsapp.CallIncoming:
            text = "Incoming call " + text
        elif call.State == whatsapp.CallMissed:
            text = "Missed call " + text
        else:
            text = "Call " + text
        if call.Timestamp > 0:
            call_at = datetime.fromtimestamp(call.Timestamp, tz=UTC)
            text = text + f" at {call_at}"
        self.send_gateway_message(text)

    async def on_wa_unsupported(self, unsupported: whatsapp.Unsupported) -> None:
        try:
            actor, room = await self.__get_contact_or_participant(
                unsupported.Chat, unsupported.Actor
            )
        except ValueError:
            warnings.warn(f"Ignoring an unsupported message: {unsupported}")
            return
        text = f"Unsupported WhatsApp message ({unsupported.Label}) from "
        if room is None:
            text += _contact_label(actor)
        else:
            text += f"{actor.name} in {_room_label(room)}"
        if unsupported.Timestamp > 0:
            sent_at = datetime.fromtimestamp(unsupported.Timestamp, tz=UTC)
            text += f" at {sent_at}"
        self.send_gateway_message(text + ": open WhatsApp to read it.")

    async def on_wa_message(self, message: whatsapp.Message) -> None:
        """
        Handle incoming message, as propagated by the WhatsApp adapter. Messages can be one of many
        types, including plain-text messages, media messages, reactions, etc., and may also include
        other aspects such as references to other messages for the purposes of quoting or correction.
        """
        # Skip handing message that's already in our message archive.
        if (
            message.Chat.IsGroup
            and message.IsHistory
            and await self.__is_message_in_archive(message.ID)
        ):
            # FIXME: this only works for messages with a body
            # Messages without body have no "legacy_msg_id" attached to them. In practice, this means
            # we fill our MAM table with (hopefully just a few) duplicate rows for all reactions, receipts,
            # displayed markers, retractions and corrections.
            return
        actor, room = await self.__get_contact_or_participant(
            message.Chat, message.Actor
        )
        actor.last_seen = datetime.now()
        if message.GroupInvite.JID:
            room = await self.rooms.get_or_create(message.GroupInvite.JID)
            self.send_gateway_message(
                f"Received group invite for {_room_label(room)} from {actor.name}, auto-joining…"
            )

        match message.Kind:
            case whatsapp.MessagePlain:
                await self.on_wa_msg_plain(message, actor, room)
            case whatsapp.MessageEdit:
                await self.on_wa_msg_edit(message, actor, room)
            case whatsapp.MessageRevoke:
                await self.on_wa_msg_revoke(message, actor, room)
            case whatsapp.MessageReaction:
                await self.on_wa_msg_reaction(message, actor, room)
            case whatsapp.MessageAttachment:
                await self.on_wa_msg_attachment(message, actor, room)
            case whatsapp.MessagePoll:
                await self.on_wa_msg_poll(message, actor, room)
            case whatsapp.MessageInteractive:
                await self.on_wa_msg_interactive(message, actor, room)

        for receipt in message.Receipts:
            await self.on_wa_receipt(receipt)
        for reaction in message.Reactions:
            await self.on_wa_message(reaction)

    def __get_timestamp(self, message: whatsapp.Message) -> datetime | None:
        return (
            datetime.fromtimestamp(message.Timestamp, tz=UTC)
            if message.Timestamp > 0
            else None
        )

    async def on_wa_msg_plain(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        actor.send_text(
            body=await self.__get_body(message, room),
            legacy_msg_id=message.ID,
            when=self.__get_timestamp(message),
            reply_to=await self.__get_reply_to(message, room),
            carbon=message.Actor.IsMe,
            link_previews=_get_link_previews(message.Preview),
        )

    async def on_wa_msg_attachment(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        attachments = await Attachment.convert_list(message.Attachments, room)
        try:
            await actor.send_files(
                attachments=attachments,
                legacy_msg_id=message.ID,
                reply_to=await self.__get_reply_to(message, room),
                when=self.__get_timestamp(message),
                carbon=message.Actor.IsMe,
            )
        finally:
            for att in message.Attachments:
                assert isinstance(att, whatsapp.Attachment)
                if path := att.TempFilePath:
                    self.log.debug("Unlinking %s", path)
                    try:
                        os.unlink(path)
                    except Exception:
                        self.log.exception("Unlinking attachment tempfile failed.")

    async def on_wa_msg_edit(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        actor.correct(
            legacy_msg_id=message.ReferenceID,
            new_text=message.Body,
            reply_to=await self.__get_reply_to(message, room),
            when=self.__get_timestamp(message),
            carbon=message.Actor.IsMe,
            correction_event_id=message.ID,
        )

    async def on_wa_msg_revoke(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        if room is None or message.OriginActor.JID == message.Actor.JID:
            actor.retract(legacy_msg_id=message.ID, carbon=message.Actor.IsMe)
        else:
            assert isinstance(actor, Participant)
            actor.moderate(legacy_msg_id=message.ID)

    async def on_wa_msg_reaction(
        self,
        message: whatsapp.Message,
        actor: Contact | Participant,
        _room: Room | None,
    ) -> None:
        emojis = [message.Body] if message.Body else []
        actor.react(legacy_msg_id=message.ID, emojis=emojis, carbon=message.Actor.IsMe)

    async def on_wa_msg_poll(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        body = f"🗳 {message.Poll.Title}"
        for option in message.Poll.Options:
            body = body + f"\n☐ {option.Title}"
        actor.send_text(
            body=body,
            legacy_msg_id=message.ID,
            reply_to=await self.__get_reply_to(message, room),
            when=self.__get_timestamp(message),
            carbon=message.Actor.IsMe,
        )

    async def on_wa_msg_interactive(
        self, message: whatsapp.Message, actor: Contact | Participant, room: Room | None
    ) -> None:
        actor.send_text(
            body=_format_interactive(message.Interactive),
            legacy_msg_id=message.ID,
            reply_to=await self.__get_reply_to(message, room),
            when=self.__get_timestamp(message),
            carbon=message.Actor.IsMe,
        )

    async def on_wa_avatar(self, avatar: whatsapp.Avatar) -> None:
        if avatar.IsGroup:
            chat: Room | Contact = await self.rooms.get_or_create(avatar.ResourceID)
        else:
            chat = await self.contacts.get_or_create(avatar.ResourceID)
        chat.avatar = Avatar(url=avatar.URL or None, unique_id=avatar.ID or None)

    async def on_presence(
        self,
        resource: str,
        show: PseudoPresenceShow,
        status: str,
        resources: dict[str, ResourceDict],
        merged_resource: ResourceDict | None,
    ) -> None:
        """
        Send outgoing availability status (i.e. presence) based on combined status of all connected
        XMPP clients.
        """
        if not merged_resource:
            self.whatsapp.SendPresence(whatsapp.PresenceUnavailable, "")  # type:ignore[no-untyped-call]
        else:
            presence = (
                whatsapp.PresenceAvailable
                if merged_resource["show"] in ["chat", ""]
                else whatsapp.PresenceUnavailable
            )
            status = (
                merged_resource["status"]
                if self.__presence_status != merged_resource["status"]
                else ""
            )
            if status:
                self.__presence_status = status
            self.whatsapp.SendPresence(presence, status)  # type:ignore[no-untyped-call]

    async def on_avatar(
        self,
        bytes_: bytes | None,
        hash_: str | None,
        type_: str | None,
        width: int | None,
        height: int | None,
    ) -> None:
        """
        Update profile picture in WhatsApp for corresponding avatar change in XMPP.
        """
        self.whatsapp.SetAvatar(
            "",
            go.Slice_byte.from_bytes(bytes_) if bytes_ else go.Slice_byte(),  # type:ignore[no-untyped-call]
        )

    async def on_search(self, form_values: dict[str, str]) -> SearchResult | None:
        """
        Searches for, and automatically adds, WhatsApp contact based on phone number. Phone numbers
        not registered on WhatsApp will be ignored with no error.
        """
        phone = form_values.get("phone")
        if not is_valid_phone_number(phone):
            raise ValueError("Not a valid phone number", phone)

        data: whatsapp.Contact = self.whatsapp.FindContact(phone)  # type:ignore[no-untyped-call]
        if not data.Actor.JID:
            return None

        contact = await self.contacts.by_wa_contact(data)
        assert contact is not None

        return SearchResult(
            fields=[FormField("phone"), FormField("jid", type="jid-single")],
            items=[{"phone": cast(str, phone), "jid": contact.jid.bare}],
        )

    async def on_preferences(
        self, previous: dict[str, object], new: Preferences
    ) -> None:
        if previous.get("roster_add_non_friends") != new["roster_add_non_friends"]:
            self.log.debug(
                "Running contact sync after group contacts in roster policy change"
            )
            # This updates the "friend" status of contacts
            for wa_contact in self.whatsapp.GetContacts(refresh=True):  # type:ignore[no-untyped-call]
                await self.contacts.by_wa_contact(wa_contact)
            # This works but is really hacky, slidge core should expose this more cleanly
            await SyncContacts.sync(self, self, self.user_jid)  # type:ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def message_is_carbon(self, c: Recipient, legacy_msg_id: str) -> bool:
        with self.xmpp.store.session() as orm:
            return bool(
                self.xmpp.store.id_map.get_xmpp(
                    orm, c._stored.id, legacy_msg_id, c.is_group
                )
            )

    def __reset_connected(self) -> None:
        if hasattr(self, "__connected") and not self.__connected.done():
            self.xmpp.loop.call_soon_threadsafe(self.__connected.cancel)
        self.__connected: asyncio.Future[str] = self.xmpp.loop.create_future()

    def __get_connected_status_message(self) -> str:
        return f"Connected as {self.user_phone}"

    async def __get_body(
        self, message: whatsapp.Message, room: Room | None = None
    ) -> str:
        body: str = message.Body
        if room:
            body = await room.replace_mentions(body)
        if message.Location.Latitude != 0 or message.Location.Longitude != 0:
            body = f"geo:{message.Location.Latitude:f},{message.Location.Longitude:f}"
            if message.Location.Accuracy > 0:
                body += ";u={message.Location.Accuracy:d}"
        if message.IsForwarded:
            body = "↱ Forwarded message:\n " + add_quote_prefix(body)
        if message.Album.IsAlbum:
            body += "Album: "
            if message.Album.ImageCount > 0:
                body += f"{message.Album.ImageCount} photos, "
            if message.Album.VideoCount > 0:
                body += f"{message.Album.VideoCount} videos"
            body = body.rstrip(" ,:")
        return body

    async def __get_reply_to(
        self, message: whatsapp.Message, room: Room | None = None
    ) -> MessageReference | None:
        if not message.ReplyID:
            return None
        reply_to = MessageReference(
            legacy_id=message.ReplyID,
            body=(
                message.ReplyBody
                if room is None
                else await room.replace_mentions(message.ReplyBody)
            ),
        )
        if self.contacts.user_legacy_id == message.OriginActor.JID:
            reply_to.author = "user"
        else:
            reply_to.author, _room = await self.__get_contact_or_participant(
                message.Chat, message.OriginActor
            )
        return reply_to

    async def __is_message_in_archive(self, legacy_msg_id: str) -> bool:
        with self.xmpp.store.session() as orm:
            return bool(
                orm.scalar(
                    sqlalchemy.exists()
                    .where(ArchivedMessage.legacy_id == legacy_msg_id)
                    .select()
                )
            )

    async def __get_contact_or_participant(
        self, chat: whatsapp.Chat, actor: whatsapp.Actor
    ) -> tuple[Contact | Participant, Room | None]:
        """
        Return either a Contact or a Participant instance for the given contact and group JIDs.
        """
        if chat.IsGroup:
            room = await self.rooms.get_or_create(chat.JID)
            if actor.IsMe:
                return room.participants.get_user(), room
            elif actor.JID:
                return (
                    await room.participants.get_or_create_by_legacy_id(actor.JID),
                    room,
                )
            else:
                assert actor.LID
                return await room.participants.get_or_create_by_legacy_id(
                    actor.LID
                ), room
        elif not actor.JID:
            raise ValueError("Contact for anonymous JID")
        else:
            return await self.contacts.get_or_create(chat.JID), None


class Attachment(LegacyAttachment):
    @staticmethod
    async def convert_list(
        attachments: list[whatsapp.Attachment], room: Room | None = None
    ) -> list[Attachment]:
        return [
            await Attachment.convert(attachment, room) for attachment in attachments
        ]

    @staticmethod
    async def convert(
        wa_attachment: whatsapp.Attachment, room: Room | None = None
    ) -> Attachment:
        content_type = wa_attachment.MIME
        caption = (
            wa_attachment.Caption
            if room is None
            else await room.replace_mentions(wa_attachment.Caption)
        )
        name = wa_attachment.Filename
        data = bytes(wa_attachment.Data) if wa_attachment.Data else None
        path = wa_attachment.TempFilePath if wa_attachment.TempFilePath else None
        return Attachment(
            content_type=content_type,
            caption=caption,
            name=name,
            data=data,
            path=path,
        )


class AutoExpiryStore:
    _AUTO_CLEANUP_INTERVAL = 60 * 60  # once per hour
    _MAXIMUM_EDIT_TIME = timedelta(minutes=20)
    _MAXIMUM_RETRACT_TIME = timedelta(days=2)

    def __init__(self) -> None:
        self._store: dict[str, datetime] = {}
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    def add(self, msg_id: str) -> None:
        self._store[msg_id] = datetime.now()

    def is_editable(self, msg_id: str) -> bool:
        return self._is_newer_than(msg_id, self._MAXIMUM_EDIT_TIME)

    def is_retractable(self, msg_id: str) -> bool:
        return self._is_newer_than(msg_id, self._MAXIMUM_RETRACT_TIME)

    def _is_newer_than(self, msg_id: str, delta: timedelta) -> bool:
        created_at = self._store.get(msg_id)
        if created_at is None:
            return False
        return datetime.now() < created_at + delta

    def _cleanup(self) -> None:
        now = datetime.now()
        to_remove: list[str] = []
        for msg_id, created_at in self._store.items():
            if now > created_at + self._MAXIMUM_RETRACT_TIME:
                to_remove.append(msg_id)
        for msg_id in to_remove:
            del self._store[msg_id]

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self._AUTO_CLEANUP_INTERVAL)
            self._cleanup()


def add_quote_prefix(text: str) -> str:
    """
    Return multi-line text with leading quote marks (i.e. the ">" character).
    """
    return "\n".join(("> " + x).strip() for x in text.split("\n")).strip()


def make_sync[**P, T](
    func: Callable[P, Coroutine[Any, Any, T]], loop: asyncio.AbstractEventLoop
) -> Callable[P, T]:
    """
    Wrap async function in synchronous operation, running against the given loop in thread-safe mode.
    """

    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        result = func(*args, **kwargs)
        future = asyncio.run_coroutine_threadsafe(result, loop)
        return future.result()

    return wrapper


def _contact_label(contact: Contact | Participant) -> str:
    return (
        f"{contact.name or 'tel:' + str(contact.jid.local)} (xmpp:{contact.jid.bare})"
    )


def _room_label(room: Room) -> str:
    return f"{room.name} xmpp:{url_quote(room.jid.user)}@{room.jid.server}"


def _format_interactive(interactive: whatsapp.Interactive) -> str:
    """
    Render a business template, buttons, interactive or list message as plain text: title, subtitle,
    body, footer, then one line per button.
    """
    blocks = []
    if interactive.Title:
        blocks.append(f"*{interactive.Title}*")
    blocks.extend(
        part
        for part in (interactive.Subtitle, interactive.Body, interactive.Footer)
        if part
    )
    for button in interactive.Buttons:
        label = ": ".join(p for p in (button.Text, button.URL or button.Phone) if p)
        blocks.append(f"▸ {label}")
    return "\n\n".join(blocks)


def _get_link_previews(preview: whatsapp.Preview) -> list[SlidgeLinkPreview]:
    if preview:
        return [
            SlidgeLinkPreview(
                about=preview.URL,
                title=preview.Title or None,
                description=preview.Description or None,
                url=None,
                image=_bytes_conversion(preview.Thumbnail),
                type=None,
                site_name=None,
            )
        ]
    return []


def _bytes_conversion(slice_byte: go.Slice_byte) -> bytes | None:
    if len(slice_byte) == 0:
        # if we call bytes() on an empty one, we get panic:
        # panic: runtime error: index out of range [0] with length 0
        return None
    return bytes(slice_byte)
