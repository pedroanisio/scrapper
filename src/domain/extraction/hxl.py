"""HXL public API.

The implementation is split at the compilation boundary: hxl_frontend turns
source into a checked AST, and hxl_runtime evaluates that AST against HTML while
collecting diagnostics. Imports remain stable through this facade.
"""

from .hxl_frontend import (
    MASTER as MASTER,
)
from .hxl_frontend import (
    OP_ARITY as OP_ARITY,
)
from .hxl_frontend import (
    TOKEN_SPEC as TOKEN_SPEC,
)
from .hxl_frontend import (
    Block as Block,
)
from .hxl_frontend import (
    Decl as Decl,
)
from .hxl_frontend import (
    Expect as Expect,
)
from .hxl_frontend import (
    Field as Field,
)
from .hxl_frontend import (
    HxlError as HxlError,
)
from .hxl_frontend import (
    Keep as Keep,
)
from .hxl_frontend import (
    Op as Op,
)
from .hxl_frontend import (
    Parser as Parser,
)
from .hxl_frontend import (
    Pipeline as Pipeline,
)
from .hxl_frontend import (
    Program as Program,
)
from .hxl_frontend import (
    Token as Token,
)
from .hxl_frontend import (
    check as check,
)
from .hxl_frontend import (
    lex as lex,
)
from .hxl_runtime import (
    Diag as Diag,
)
from .hxl_runtime import (
    Evaluator as Evaluator,
)
from .hxl_runtime import (
    compile_rule as compile_rule,
)
from .hxl_runtime import (
    extract as extract,
)
from .hxl_runtime import (
    report as report,
)

__all__ = [
    "MASTER",
    "OP_ARITY",
    "TOKEN_SPEC",
    "Block",
    "Decl",
    "Diag",
    "Evaluator",
    "Expect",
    "Field",
    "HxlError",
    "Keep",
    "Op",
    "Parser",
    "Pipeline",
    "Program",
    "Token",
    "check",
    "compile_rule",
    "extract",
    "lex",
    "report",
]
