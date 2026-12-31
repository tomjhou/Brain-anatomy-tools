"""hold_input and input_holder of src/modal_window.py, for the modules of this folder (which may be run without src on the path)."""
import os
import sys

try:
    from modal_window import hold_input, input_holder            # noqa: F401
except ImportError:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))     # (after this folder: its modules come first)
    from modal_window import hold_input, input_holder            # noqa: F401
