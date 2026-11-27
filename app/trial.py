"""兼容性别名模块：trial 命名的试装入口。"""
from .fit import *  # noqa: F401,F403
from .fit import (build_case_inputs, evaluate_arrangements,
                  evaluate_fittings, find_arrangements, find_fittings,
                  get_session, normalize_choice, preview_parsed,
                  save_session)
