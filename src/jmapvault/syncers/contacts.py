from typing import Any

from jmapvault.engine import SyncContext
from jmapvault.syncers.exclusions import ContainerKind
from jmapvault.syncers.objects import ObjectSyncer
from jmapvault.vcard import jscontact_to_vcard

CARD_STATE = "ContactCard"
BOOK_STATE = "AddressBook"


class ContactsSyncer(ObjectSyncer):
    """Contacts sync (RFC 9610): one native JSContact JSON file per card, plus a vCard.

    A card may sit in several address books; see ``ObjectSyncer``.
    """

    data_type = "contacts"
    capabilities = ("urn:ietf:params:jmap:contacts",)
    object_type = CARD_STATE
    container_type = BOOK_STATE
    container_ids_key = "addressBookIds"
    container_index_name = "addressbooks"
    export_suffix = ".vcf"
    kind = ContainerKind(
        data_type="contacts",
        object_type=CARD_STATE,
        container_type=BOOK_STATE,
        membership_key="addressBookIds",
        hierarchical=False,
        plural="address books",
        rules=lambda profile: (profile.contacts.exclude_address_books, []),
    )

    def object_path(
        self, ctx: SyncContext, container_id: str, object_id: str, *, suffix: str = ".json"
    ) -> str:
        return ctx.store.contact_path(ctx.account_id, container_id, object_id, suffix=suffix)

    def wants_export(self, ctx: SyncContext) -> bool:
        return "vcard" in ctx.profile.contacts.exports

    def render_export(self, wire: dict[str, Any]) -> bytes:
        return jscontact_to_vcard(wire).encode()
