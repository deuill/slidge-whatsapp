from __future__ import annotations

import re
import warnings
from logging import getLevelName, getLogger
from pathlib import Path
from typing import Any

from slidge import BaseGateway, global_config
from slidge.command import FormField, commands_from_module
from slidge.db.meta import JSONSerializable
from slidge.util.types import LocalpartType
from slixmpp import JID
from slixmpp.exceptions import XMPPError

from . import command, config
from .generated import whatsapp
from .session import ModuleData, Session

REGISTRATION_INSTRUCTIONS = (
    "Continue and scan the resulting QR codes on your main device, or alternatively, "
    "use the 'pair-phone' command to complete registration. More information at "
    "https://slidge.im/docs/slidge-whatsapp/main/user/registration.html"
)

WELCOME_MESSAGE = (
    "Thank you for registering! Please scan the following QR code on your main device "
    "or use the 'pair-phone' command to complete registration, or type 'help' to list "
    "other available commands."
)


class Gateway(BaseGateway[Session, Any, ModuleData]):
    COMPONENT_NAME = "WhatsApp (slidge)"
    COMPONENT_TYPE = "whatsapp"
    COMPONENT_AVATAR = "https://www.whatsapp.com/apple-touch-icon.png"
    ROSTER_GROUP = "WhatsApp"

    REGISTRATION_INSTRUCTIONS = REGISTRATION_INSTRUCTIONS
    WELCOME_MESSAGE = WELCOME_MESSAGE
    REGISTRATION_FIELDS = ()

    PREFERENCES = [  # noqa
        *BaseGateway.PREFERENCES,
        FormField(
            var="enable_link_previews",
            label="Generate link previews for URLs sent in outgoing messages",
            value="true",
            required=True,
            type="boolean",
        ),
        FormField(
            var="roster_add_non_friends",
            label="Synchronize non-friends (such as group participants) to the XMPP roster",
            value="true",
            required=True,
            type="boolean",
        ),
    ]

    SEARCH_FIELDS = (FormField(var="phone", label="Phone number", required=True),)

    MARK_ALL_MESSAGES = True
    THREADS = False
    ROOMS = True
    PROPER_RECEIPTS = True

    COMMANDS = BaseGateway.COMMANDS + commands_from_module(command)

    def __init__(self) -> None:
        super().__init__()
        self.whatsapp = whatsapp.NewGateway()  # type:ignore[no-untyped-call]
        self.whatsapp.Name = "Slidge on " + str(global_config.JID)
        self.whatsapp.LogLevel = getLevelName(getLogger().level)

        assert config.DB_PATH is not None
        Path(config.DB_PATH.parent).mkdir(exist_ok=True)
        self.whatsapp.DBPath = str(config.DB_PATH) + config.DB_PARAMS

        (global_config.HOME_DIR / "tmp").mkdir(exist_ok=True)
        self.whatsapp.TempDir = str(global_config.HOME_DIR / "tmp")
        self.whatsapp.Init()

    def localpart_to_legacy_id(self, localpart: str) -> tuple[LocalpartType, str]:
        prefix, wa_id = localpart[0], localpart[1:]
        match prefix:
            case "-":
                self.raise_if_not_int(wa_id)
                return "contact", f"{wa_id}@lid"
            case "+":
                self.raise_if_not_int(wa_id)
                return "contact", f"{wa_id}@{whatsapp.DefaultUserServer}"
            case "#":
                return "room", f"{wa_id}@{whatsapp.DefaultGroupServer}"
            case _:
                raise XMPPError("bad-request", f"Not a valid localpart {localpart!r}")

    @staticmethod
    def raise_if_not_int(wa_id: str) -> None:
        if not re.match(r"\d+", wa_id):
            raise XMPPError("bad-request", f"{wa_id!r} is not an integer")

    def legacy_id_to_localpart(self, type_: LocalpartType, legacy_id: str) -> str:
        wa_local, domain = legacy_id.split("@")
        match domain, type_:
            case "lid", "contact":
                return f"-{wa_local}"
            case whatsapp.DefaultUserServer, "contact":
                return f"+{wa_local}"
            case whatsapp.DefaultGroupServer, "room":
                return f"#{wa_local}"
            case _:
                raise XMPPError(
                    "internal-server-error", f"{legacy_id!r} cannot be a {type_}"
                )

    async def validate(
        self, user_jid: JID, registration_form: JSONSerializable
    ) -> None:
        """
        Validate registration form. A no-op for WhatsApp, as actual registration takes place
        after in-band registration commands complete; see :meth:`.Session.login` for more.
        """

    async def unregister(self, session: Session) -> None:
        """
        Logout from the active WhatsApp session. This will also force a remote log-out, and thus
        require pairing on next login. For simply disconnecting the active session, look at the
        :meth:`.Session.logout` function.
        """
        session.whatsapp.Logout()  # type:ignore[no-untyped-call]
        try:
            device_id = session.legacy_module_data["device_id"]
            self.whatsapp.CleanupSession(whatsapp.LinkedDevice(ID=device_id))  # type:ignore[no-untyped-call]
        except KeyError:
            pass
        except RuntimeError as err:
            log.error("Failed to clean up WhatsApp session: %s", err)


log = getLogger(__name__)

# workaround until slidge core does something for anon/nonanon mixed troups
warnings.filterwarnings("ignore", ".*Private group but.*")
