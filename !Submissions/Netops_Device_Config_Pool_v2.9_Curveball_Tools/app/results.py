"""The result of an audit or a device scan, as one typed object instead of a dict with seven string keys."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import settings
from parse import classify, device_type, stem_name

Hit = tuple[int, str]  # (line number, stripped line text)


@dataclass
class AuditResult:
    """devices: every readable config file (matched + missing for an audit; all of them for a plain device scan).
    matched / missing: only filled by an audit - which devices have / lack the audited line.
    audited: True for an audit, False for a device scan (where matched/missing stay empty)."""
    devices: list[str] = field(default_factory=list)
    matched: list[tuple[str, list[Hit]]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    empty: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (path, reason)
    errors: list[tuple[str, str]] = field(default_factory=list)    # (path, message)
    info: dict[str, tuple[str, str]] = field(default_factory=dict)  # path -> (hostname, loopback)
    models: dict[str, str] = field(default_factory=dict)           # path -> model
    serials: dict[str, str] = field(default_factory=dict)          # path -> serial number (only ever filled from NetBox)
    roles: dict[str, str] = field(default_factory=dict)            # path -> NetBox device role (only ever from NetBox)
    via_ip: set[str] = field(default_factory=set)                  # paths whose NetBox device was found by IP, not name
    nb_matched: set[str] = field(default_factory=set)              # paths NetBox knew (by name, VM or IP) after a sync
    config_serials: dict[str, str] = field(default_factory=dict)   # path -> serial read from the config text itself
    audited: bool = False

    # ---- lookups (always safe: unknown files fall back to the filename / empty strings)
    def info_for(self, path: str) -> tuple[str, str]:
        host, loop = self.info.get(path) or (None, None)
        return (host or stem_name(path)), (loop or "")  # never None

    def model_for(self, path: str) -> str:
        return self.models.get(path, "") or ""

    def serial_for(self, path: str) -> str:
        """NetBox's serial number, else the one written in the config (Cisco 'license udi'), else ''."""
        return self.serials.get(path) or self.config_serials.get(path) or ""

    def type_for(self, path: str) -> str:
        """Router / Switch / Firewall / Unknown, from the NetBox role with the model as backup."""
        return device_type(self.roles.get(path, ""), self.model_for(path), settings.DEVICE_ROLE_MAP)

    def group_for(self, path: str) -> str:
        host, loop = self.info_for(path)
        return classify(host, loop, path)

    # ---- views
    def filtered(self, keep: Callable[[str], bool]) -> "AuditResult":
        """Copy containing only the files whose path satisfies keep(path). info/models/serials are shared, not copied."""
        return AuditResult(
            devices=[p for p in self.devices if keep(p)],
            matched=[m for m in self.matched if keep(m[0])],
            missing=[p for p in self.missing if keep(p)],
            empty=[p for p in self.empty if keep(p)],
            skipped=[s for s in self.skipped if keep(s[0])],
            errors=[e for e in self.errors if keep(e[0])],
            info=self.info, models=self.models, serials=self.serials, roles=self.roles, via_ip=self.via_ip,
            nb_matched=self.nb_matched, config_serials=self.config_serials, audited=self.audited,
        )

    def counts(self) -> dict[str, int]:
        return {
            "audited": len(self.devices),
            "with_line": len(self.matched),
            "missing_line": len(self.missing),
            "empty": len(self.empty),
            "skipped": len(self.skipped),
            "errors": len(self.errors),
        }
