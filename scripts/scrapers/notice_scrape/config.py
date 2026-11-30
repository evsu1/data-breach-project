"""Source URLs and filesystem defaults shared by the launcher and worker."""

from pathlib import Path


DATA_ROOT = Path("/users/e/v/evsu1/data")
SOURCES = {
    "washington": ("WA", "https://www.atg.wa.gov/data-breach-notifications"),
    "idaho": ("ID", "https://www.ag.idaho.gov/consumer-protection/security-breaches/"),
    "montana": ("MT", "https://www.dojmt.gov/office-of-consumer-protection/reported-data-breaches/"),
    "vermont": ("VT", "https://ago.vermont.gov/categories/security-breach-notices"),
    "south_carolina": ("SC", "https://consumer.sc.gov/identity-theft-unit/security-breach-notices"),
    "iowa": ("IA", "https://www.iowaattorneygeneral.gov/for-consumers/security-breach-notifications"),
}
