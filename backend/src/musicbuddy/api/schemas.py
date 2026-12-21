"""Pydantic API schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Role = Literal["admin", "member"]
Theme = Literal[
    "dark",
    "light",
    "system",
    "tokyo-night",
    "tokyo-night-storm",
    "tokyo-night-day",
    "catppuccin-latte",
    "catppuccin-frappe",
    "catppuccin-macchiato",
    "catppuccin-mocha",
]


class UserOut(BaseModel):
    id: int
    name: str
    role: Role
    theme: Theme
    avatar: str | None = None


class SessionOut(BaseModel):
    user: UserOut | None
    csrf: str
    demo: bool
    bootstrap: bool


class VersionOut(BaseModel):
    version: str


class BootstrapIn(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class PlexAuthOut(BaseModel):
    url: str


class ThemeIn(BaseModel):
    theme: Theme


class OkOut(BaseModel):
    ok: bool
