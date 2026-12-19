"""Text constraints shared by request models."""

from typing import Annotated, Final

from pydantic import StringConstraints

# No name, email or key needs a C0 or C1 control, a line separator or a bidi override.
PRINTABLE: Final = r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]*$"
# PRINTABLE with tab, line feed and carriage return allowed.
MULTILINE_PRINTABLE: Final = (
    r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]*$"
)

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=PRINTABLE)
]
