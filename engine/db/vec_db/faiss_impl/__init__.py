# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
def __getattr__(name: str):
    if name == "FaissVecDB":
        from .vec_db import FaissVecDB

        return FaissVecDB
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["FaissVecDB"]
