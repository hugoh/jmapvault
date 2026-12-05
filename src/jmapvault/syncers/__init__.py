from jmapvault.engine import Syncer
from jmapvault.syncers.calendars import CalendarsSyncer
from jmapvault.syncers.contacts import ContactsSyncer
from jmapvault.syncers.mail import MailSyncer
from jmapvault.syncers.settings import SettingsSyncer
from jmapvault.syncers.sieve import SieveSyncer


def default_syncers() -> dict[str, Syncer]:
    return {
        syncer.data_type: syncer
        for syncer in (
            MailSyncer(),
            ContactsSyncer(),
            CalendarsSyncer(),
            SieveSyncer(),
            SettingsSyncer(),
        )
    }
