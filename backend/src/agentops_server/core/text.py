"""Text constraints shared by request models."""

from typing import Annotated, Final

from pydantic import StringConstraints

# PostgreSQL text rejects NUL, and no name or email needs a control character.
PRINTABLE: Final = r"^[^\x00-\x1f\x7f]*$"

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=PRINTABLE)
]
