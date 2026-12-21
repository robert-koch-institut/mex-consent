"""Seed the backend with artificial data and matching LDAP test users.

Run this against a backend with write access, e.g. the one from `compose.yaml`:

    MEX_BACKEND_API_KEY=write_key uv run python scripts/seed_test_users.py

Because `mex-artificial` draws all of its values from a fixed seed, the items are
deterministic: the same seed always yields the same persons, hence the same LDAP
accounts. Only the identifiers vary, because the backend assigns those, and it keeps
assigning the same ones as long as it is not flushed, which makes re-runs idempotent.

The first couple of artificial persons are anchored on their LDAP account name, so that
logging into the consent service as one of them resolves to the very person that the
artificial activities and resources reference. The same persons are written as seed
files to `assets/raw-data/slapd/`, which the `mex-testing/slapd` image loads when
mounted at `/seed`, so run this script whenever the seed or the item count below
changes to keep both sides in sync. The account names and passwords follow the rules
of that image, e.g. `GleichB` / `gleich123` for Brauchen Gleich.
"""

import json
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from mex.artificial.helpers import create_artificial_extracted_items
from mex.common.backend_api.connector import BackendApiConnector
from mex.common.cli import entrypoint
from mex.common.logging import logger
from mex.common.models import AnyExtractedModel, ExtractedPerson
from mex.common.types import Identifier, IdentityProvider
from mex.consent.settings import ConsentSettings

# keep the seed and count stable, otherwise the ldap seed files need regenerating
SEED: Final = 0
COUNT: Final = 100

SEED_DIR: Final = Path(__file__).parent.parent / "assets" / "raw-data" / "slapd"
LDAP_DOMAIN: Final = "ldapmock.local"
LDAP_DEPARTMENT: Final = "fg99"
LDAP_USER_COUNT: Final = 3
# the groups mirror the access levels of the mock: test users take turns, so that
# every other one of them ends up with write instead of just read access
LDAP_WRITE_ACCESS_GROUP: Final = "Abteilung_21"
LDAP_READ_ACCESS_GROUP: Final = "Fachgebiet_99"

# faker produces german words, which ldap account names cannot carry verbatim
UMLAUT_TRANSLATION: Final = str.maketrans(
    {
        "Ä": "Ae",
        "Ö": "Oe",
        "Ü": "Ue",
        "ß": "ss",
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
    }
)


@dataclass(frozen=True)
class LDAPTestUser:
    """An LDAP account that was derived from an artificial person."""

    uid: str
    given_name: str
    surname: str
    employee_id: str

    @property
    def display_name(self) -> str:
        """Return the full name of this account."""
        return f"{self.given_name} {self.surname}"

    @property
    def mail(self) -> str:
        """Return the mock email address of this account."""
        return f"{self.uid}@{LDAP_DOMAIN}"

    @property
    def password(self) -> str:
        """Return the cleartext password of this account."""
        return f"{self.surname.lower()}123"


def _ascii_words(values: Sequence[str]) -> list[str]:
    """Split the given values into capitalized, ascii-only single words."""
    words = []
    for value in values:
        for word in value.translate(UMLAUT_TRANSLATION).split():
            ascii_word = "".join(
                character
                for character in unicodedata.normalize("NFKD", word)
                if character.isascii() and character.isalnum()
            )
            if ascii_word:
                words.append(ascii_word.capitalize())
    return words


def _split_name(person: ExtractedPerson) -> tuple[str, str]:
    """Reduce the name lists of an artificial person to one given name and surname."""
    fallback = _ascii_words([person.identifierInPrimarySource])
    given_names = (
        _ascii_words(person.givenName)
        or _ascii_words(person.fullName)
        or _ascii_words(person.familyName)
        or fallback
    )
    surnames = (
        _ascii_words(person.familyName)
        or _ascii_words(person.fullName)
        or _ascii_words(person.givenName)
        or fallback
    )
    return given_names[0], surnames[-1]


def _to_ldap_test_users(persons: list[ExtractedPerson]) -> list[LDAPTestUser]:
    """Derive one LDAP account per given artificial person.

    The account names mirror the slapd image: surname plus the given name's initial,
    with the lowest free number appended if that is taken, e.g. `GleichB2`.
    """
    users: list[LDAPTestUser] = []
    taken_uids: set[str] = set()
    for person in persons:
        given_name, surname = _split_name(person)
        name = uid = f"{surname}{given_name[0]}"
        number = 1
        while uid.casefold() in taken_uids:
            number += 1
            uid = f"{name}{number}"
        taken_uids.add(uid.casefold())
        users.append(
            LDAPTestUser(
                uid=uid,
                given_name=given_name,
                surname=surname,
                employee_id=person.identifierInPrimarySource,
            )
        )
    return users


def _anchor_person_on_account(
    person: ExtractedPerson, user: LDAPTestUser
) -> ExtractedPerson:
    """Rewrite an artificial person to match the LDAP account derived from it.

    Anchoring the person on its LDAP account name makes the backend assign the same
    identifiers to the person that it assigns when that account logs in.
    """
    return person.model_copy(
        update={
            "identifierInPrimarySource": user.uid,
            "email": [user.mail],
            "familyName": [user.surname],
            "fullName": [user.display_name],
            "givenName": [user.given_name],
        }
    )


def _replace_references(
    item: AnyExtractedModel,
    replacements: dict[Identifier, Identifier],
) -> AnyExtractedModel:
    """Point all references of the given item at the replacement identifiers."""
    update: dict[str, Any] = {}
    for field in type(item).model_fields:
        value = getattr(item, field)
        if isinstance(value, list):
            replaced = [
                replacements.get(entry, entry)
                if isinstance(entry, Identifier)
                else entry
                for entry in value
            ]
            if replaced != value:
                update[field] = replaced
        elif isinstance(value, Identifier) and value in replacements:
            update[field] = replacements[value]
    return item.model_copy(update=update) if update else item


def _render_seed(users: list[LDAPTestUser]) -> dict[str, list[dict[str, Any]]]:
    """Render the LDAP test users and their units as slapd seed files.

    The items follow `SeedPerson` and `SeedOrganizationalUnit` from mex-common. Every
    user is in `fg99`, and the users take turns joining the write and read access
    groups, so that every other one of them ends up with write instead of read access.
    """
    persons = [
        {
            "identifier": user.employee_id,
            "email": [user.mail],
            "familyName": [user.surname],
            "fullName": [user.display_name],
            "givenName": [user.given_name],
            "memberOf": [
                LDAP_DEPARTMENT,
                LDAP_WRITE_ACCESS_GROUP if index % 2 == 0 else LDAP_READ_ACCESS_GROUP,
            ],
        }
        for index, user in enumerate(users)
    ]
    units = [
        {
            "identifier": identifier,
            "name": [{"language": "de", "value": name}],
        }
        for identifier, name in (
            (LDAP_DEPARTMENT, "Fachgebiet 99"),
            (LDAP_WRITE_ACCESS_GROUP, "Abteilung 21"),
            (LDAP_READ_ACCESS_GROUP, "Fachgebiet 99"),
        )
    ]
    return {"persons.json": persons, "organizational-units.json": units}


def _write_seed(users: list[LDAPTestUser]) -> None:
    """Write the slapd seed files for the given LDAP test users."""
    SEED_DIR.mkdir(parents=True, exist_ok=True)
    for name, items in _render_seed(users).items():
        content = json.dumps(items, indent=4, ensure_ascii=False)
        (SEED_DIR / name).write_text(f"{content}\n", encoding="utf-8")


@entrypoint()
def seed_test_users() -> None:
    """Ingest artificial items and refresh the LDAP test user seed files."""
    settings = ConsentSettings.get()
    # only the backend may assign identifiers, it rejects items that bring their own
    settings.identity_provider = IdentityProvider.BACKEND

    items = create_artificial_extracted_items(seed=SEED, count=COUNT)
    persons = [item for item in items if isinstance(item, ExtractedPerson)]
    test_persons = persons[:LDAP_USER_COUNT]
    users = _to_ldap_test_users(test_persons)

    anchored = [
        _anchor_person_on_account(person, user)
        for person, user in zip(test_persons, users, strict=True)
    ]
    anchored_by_original_id = {
        person.identifierInPrimarySource: anchor
        for person, anchor in zip(test_persons, anchored, strict=True)
    }
    replacements: dict[Identifier, Identifier] = {
        person.stableTargetId: anchor.stableTargetId
        for person, anchor in zip(test_persons, anchored, strict=True)
    }
    seeded = [
        anchored_by_original_id.get(item.identifierInPrimarySource)
        or _replace_references(item, replacements)
        for item in items
    ]

    _write_seed(users)
    logger.info("wrote %s ldap test users to %s", len(users), SEED_DIR)

    connector = BackendApiConnector.get()
    connector.ingest(seeded)
    logger.info("ingested %s artificial items", len(seeded))


if __name__ == "__main__":
    seed_test_users()
