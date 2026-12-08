"""Local program that stores Avanza login credentials for unattended re-login.

Run on the machine that hosts the server, by its owner:

    avanza-mcp-login-setup            # small window (default)
    avanza-mcp-login-setup --console  # hidden prompts in a terminal
    avanza-mcp-login-setup --remove   # delete stored credentials

The credentials are verified with a real login before anything is saved, and
are written only to the native OS credential store (Windows Credential
Manager). Nothing is printed, logged or sent anywhere except to Avanza.
"""

import argparse
import asyncio
import getpass
import logging
import sys

from ..client.password_login import LoginCredentials, PasswordLoginError
from .password_login import (
    clear_backoff,
    create_login_credential_store,
    login_with_credentials,
)
from .store import AuthStoreError, create_session_store

_MESSAGES = {
    "invalid_credentials": "Avanza nekade inloggningen. Kontrollera användarnamn, "
    "lösenord och TOTP-nyckeln och försök igen.",
    "network": "Kunde inte nå Avanza. Kontrollera internet och försök igen.",
    "unsupported_second_factor": "Kontot kräver en annan tvåfaktorsmetod än "
    "autentiseringsapp (TOTP). Aktivera 'Annan app för tvåfaktorsinloggning' hos Avanza.",
    "credential_store": "Windows Credential Manager gick inte att använda.",
    "forbidden": "Avanza spärrade inloggningsförsöket tillfälligt. Vänta några minuter "
    "och försök igen.",
}


async def configure(credentials: LoginCredentials) -> str | None:
    """Verify by logging in, then store credentials and the fresh session."""
    try:
        session = await login_with_credentials(credentials)
    except PasswordLoginError as error:
        return error.code
    try:
        await create_login_credential_store().save(credentials)
        await create_session_store().save(session)
    except AuthStoreError:
        return "credential_store"
    clear_backoff()
    return None


async def remove() -> str | None:
    try:
        await create_login_credential_store().delete()
    except AuthStoreError:
        return "credential_store"
    clear_backoff()
    return None


def _message(code: str | None) -> str:
    if code is None:
        return "Klart. Inloggningen fungerade och uppgifterna är sparade i Windows Credential Manager."
    return _MESSAGES.get(code, f"Inloggningen misslyckades ({code}).")


def _console() -> int:
    username = input("Avanza användarnamn: ").strip()
    password = getpass.getpass("Lösenord (syns inte): ")
    secret = getpass.getpass("TOTP-nyckel (syns inte): ")
    try:
        credentials = LoginCredentials(username, password, secret)
    except ValueError:
        print("Uppgifterna är ofullständiga eller TOTP-nyckeln är ogiltig.")
        return 1
    code = asyncio.run(configure(credentials))
    print(_message(code))
    return 0 if code is None else 1


def _window() -> int:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.title("Avanza automatisk inloggning")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    tk.Label(
        root,
        text="Uppgifterna sparas bara i Windows Credential Manager på den här datorn.",
        wraplength=360,
        justify="left",
    ).grid(row=0, column=0, columnspan=2, padx=12, pady=(12, 8), sticky="w")

    fields: dict[str, tk.Entry] = {}
    for row, (key, label, hidden) in enumerate(
        (
            ("username", "Användarnamn", False),
            ("password", "Lösenord", True),
            ("secret", "TOTP-nyckel", True),
        ),
        start=1,
    ):
        tk.Label(root, text=label).grid(row=row, column=0, padx=12, pady=4, sticky="w")
        entry = tk.Entry(root, width=34, show="•" if hidden else "")
        entry.grid(row=row, column=1, padx=12, pady=4)
        fields[key] = entry
    status = tk.Label(root, text="", fg="#555")
    status.grid(row=4, column=0, columnspan=2, padx=12, sticky="w")
    result = {"code": 1}

    def submit() -> None:
        try:
            credentials = LoginCredentials(
                fields["username"].get().strip(),
                fields["password"].get(),
                fields["secret"].get(),
            )
        except ValueError:
            messagebox.showerror(
                "Avanza", "Fyll i alla fält. TOTP-nyckeln ska vara bokstäver och siffror från Avanza."
            )
            return
        status.config(text="Testar inloggningen hos Avanza…")
        root.update()
        code = asyncio.run(configure(credentials))
        fields["password"].delete(0, "end")
        fields["secret"].delete(0, "end")
        if code is None:
            result["code"] = 0
            messagebox.showinfo("Avanza", _message(code))
            root.destroy()
        else:
            status.config(text="")
            messagebox.showerror("Avanza", _message(code))

    tk.Button(root, text="Testa och spara", command=submit).grid(
        row=5, column=1, padx=12, pady=12, sticky="e"
    )
    fields["username"].focus_set()
    root.mainloop()
    return result["code"]


def main() -> int:
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="Store Avanza login for unattended re-login.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--console", action="store_true", help="prompt in the terminal")
    group.add_argument("--remove", action="store_true", help="delete stored credentials")
    args = parser.parse_args()
    if args.remove:
        code = asyncio.run(remove())
        print("Borttaget." if code is None else _message(code))
        return 0 if code is None else 1
    if args.console:
        return _console()
    return _window()


if __name__ == "__main__":
    sys.exit(main())
