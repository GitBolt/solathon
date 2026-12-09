from __future__ import annotations

from collections.abc import Iterable

from ..publickey import PublicKey
from .instructions import AccountMeta, Instruction


def ordered_account_metas(
    fee_payer: PublicKey,
    instructions: Iterable[Instruction],
    signer_public_keys: Iterable[PublicKey] = (),
) -> list[AccountMeta]:
    """Compile and order canonical Solana account metas.

    Order:
    1. Fee payer (always first, writable signer)
    2. Other writable signers (in first-seen order)
    3. Readonly signers (in first-seen order)
    4. Writable non-signers (in first-seen order)
    5. Readonly non-signers (in first-seen order)
    """
    metas: dict[PublicKey, AccountMeta] = {}

    for instruction in instructions:
        for meta in instruction.keys:
            pk = meta.public_key
            if not isinstance(pk, PublicKey):
                pk = PublicKey(pk)
            current = metas.get(pk)
            if current is None:
                metas[pk] = AccountMeta(pk, meta.is_signer, meta.is_writable)
            else:
                if meta.is_signer:
                    current.is_signer = True
                if meta.is_writable:
                    current.is_writable = True

        prog_id = instruction.program_id
        if not isinstance(prog_id, PublicKey):
            prog_id = PublicKey(prog_id)
        if prog_id not in metas:
            metas[prog_id] = AccountMeta(prog_id, False, False)

    for pk in signer_public_keys:
        if not isinstance(pk, PublicKey):
            pk = PublicKey(pk)
        current = metas.get(pk)
        if current is None:
            metas[pk] = AccountMeta(pk, True, False)
        else:
            current.is_signer = True

    if not isinstance(fee_payer, PublicKey):
        fee_payer = PublicKey(fee_payer)
    payer_meta = AccountMeta(fee_payer, True, True)
    metas.pop(fee_payer, None)

    writable_signers: list[AccountMeta] = []
    readonly_signers: list[AccountMeta] = []
    writable_unsigned: list[AccountMeta] = []
    readonly_unsigned: list[AccountMeta] = []

    for meta in metas.values():
        if meta.is_signer:
            if meta.is_writable:
                writable_signers.append(meta)
            else:
                readonly_signers.append(meta)
        elif meta.is_writable:
            writable_unsigned.append(meta)
        else:
            readonly_unsigned.append(meta)

    return [
        payer_meta,
        *writable_signers,
        *readonly_signers,
        *writable_unsigned,
        *readonly_unsigned,
    ]
