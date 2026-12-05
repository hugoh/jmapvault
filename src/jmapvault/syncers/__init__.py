from jmapvault.engine import Syncer
from jmapvault.syncers.mail import MailSyncer


def default_syncers() -> dict[str, Syncer]:
    return {syncer.data_type: syncer for syncer in (MailSyncer(),)}
