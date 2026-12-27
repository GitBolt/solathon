"""One-call helpers: airdrop, send SOL, create a token, mint it, send it.

Uses test funds only. Start a local validator first (`solana-test-validator`),
or pass a devnet URL:

    python example/helpers.py
    python example/helpers.py https://api.devnet.solana.com
"""

from __future__ import annotations

import sys

from solathon import Client, Keypair, SimulationError


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899"
    wallet = Keypair()  # A throwaway wallet for the demonstration.
    friend = Keypair().public_key

    with Client(url) as client:
        client.airdrop(wallet, sol=1)
        print("balance:", client.get_sol_balance(wallet), "SOL")

        signature = client.transfer_sol(wallet, friend, sol="0.01", memo="hello")
        print("sent 0.01 SOL:", signature)

        token = client.create_token(wallet, decimals=6, name="Example", symbol="EXM")
        client.mint_tokens(wallet, token.mint, amount="1000")
        client.transfer_token(wallet, friend, token.mint, amount="2.5")
        print("friend holds:", client.get_token_balance(friend, token.mint).ui_amount)

        try:
            client.transfer_sol(wallet, friend, sol=100)
        except SimulationError as error:
            # Nothing was sent: the node rejected the simulation.
            print("refused before sending:", str(error).splitlines()[0])


if __name__ == "__main__":
    main()
