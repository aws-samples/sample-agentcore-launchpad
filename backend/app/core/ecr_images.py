"""One spelling of a private ECR image.

`parse` is the only place that reads an image address. Whatever is looked up, checked,
written into a role or given to AgentCore afterwards comes from the `ImageRef`, never from
the text again. Only the form ECR itself prints is an image: nothing is trimmed, lower-cased
or completed, so two addresses that look the same are the same.
"""

import re
from dataclasses import dataclass, replace

# ECR's own pattern for a repository name; `fullmatch`, so no trailing line break
_NAME = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
_IMAGE = re.compile(
    r"(?P<account>[0-9]{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com/"
    rf"(?P<repository>{_NAME}(?:/{_NAME})*)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})|@(?P<digest>sha256:[0-9a-f]{64}))"
)


@dataclass(frozen=True)
class ImageRef:
    account_id: str
    region: str
    repository: str
    tag: str | None = None  # exactly one of the two
    digest: str | None = None

    @property
    def uri(self) -> str:
        reference = f"@{self.digest}" if self.digest else f":{self.tag}"
        return (f"{self.account_id}.dkr.ecr.{self.region}.amazonaws.com/"
                f"{self.repository}{reference}")

    @property
    def image_id(self) -> dict[str, str]:
        """The `imageIds` entry of an ECR call."""
        return {"imageDigest": self.digest} if self.digest else {"imageTag": str(self.tag)}

    def at(self, digest: str) -> "ImageRef":
        return replace(self, tag=None, digest=digest)


def parse(uri: object) -> ImageRef | None:
    """The image ``uri`` names, or None: a public registry, no tag, a tag and a digest, a
    port, upper case or a space in the repository, …"""
    match = _IMAGE.fullmatch(uri) if isinstance(uri, str) else None
    if match is None or len(match["repository"]) > 256:
        return None
    return ImageRef(match["account"], match["region"], match["repository"],
                    match["tag"], match["digest"])
