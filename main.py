"""
Foc&US — AI-Powered Attention and Posture Tracking System
Project: FOC-US-26 | Izmir Democracy University | MIS Dept.
"""
import sys
import os

# Allow imports from project root when running main.py directly
sys.path.insert(0, os.path.dirname(__file__))

import tkinter as tk
from tkinter import messagebox

from core.detector import ModelFileError
from ui.app import FocUSApp

EXIT_MODEL_FILE = 3     # foc_us.bat: the message below was already shown


def show_model_error(err: ModelFileError):
    messagebox.showerror(
        "Foc&US cannot start",
        f"{err}\n\nFoc&US needs this file to estimate posture and gaze. Running setup.bat does "
        f"not restore it.\n\nTo fix this, download the project again from "
        f"https://github.com/femir16-16/foc-us and copy its models folder to:\n{err.path.parent}"
        f"\n\nYour saved sessions and settings are not affected.")


def main():
    root = tk.Tk()
    root.minsize(920, 580)

    try:
        app = FocUSApp(root)
    except ModelFileError as err:
        root.withdraw()
        show_model_error(err)
        root.destroy()
        sys.exit(EXIT_MODEL_FILE)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    # Center window on screen
    root.update_idletasks()
    w = root.winfo_reqwidth()
    h = root.winfo_reqheight()
    x = (root.winfo_screenwidth()  - w) // 2
    y = (root.winfo_screenheight() - h) // 2
    root.geometry(f"+{x}+{y}")

    root.mainloop()


if __name__ == "__main__":
    main()
