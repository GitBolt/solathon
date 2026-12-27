from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

import httpx

if TYPE_CHECKING:
    from .actions import CreatedToken, TokenBalance
    from .core.instructions import Instruction, NonceAccount
    from .keypair import Keypair
    from .token import TokenAccount, TokenMint
    from .versioned import AddressLookupTableAccount

from . import actions as _actions
from .core.http import AsyncHTTPClient, first_signature
from .core.rpc import (
    DEFAULT_BLOCKHASH,
    TransactionStatusError,
    accounts_requests_per_batch,
    block_height_value,
    check_returned_signature,
    commitment_reached,  # noqa: F401  (importable from here since 3.0)
    confirmation_reached,
    expired_error,
    has_landed,
    latest_blockhash_value,
    malformed_status_guard,
    needs_blockhash,
    order_batch_responses,
    poll_failure_delay,
    response_context_slot,
    signature_status_payload,
    submission_outcome_unknown,
    timeout_error,
    token_program_ids,
    transaction_signature_value,
    unknown_outcome_error,
    unwrap_method_result,
    unwrap_rpc_envelope,
    validate_confirmation_polling,
    validate_raw_options,
    validate_send_and_confirm,
)
from .core.types import (
    AccountInfo,
    AccountInfoType,
    Block,
    BlockCommitment,
    BlockCommitmentType,
    BlockHash,
    BlockHashType,
    BlockProduction,
    BlockProductionType,
    BlockType,
    ClusterNode,
    ClusterNodeType,
    Commitment,
    Epoch,
    EpochSchedule,
    EpochScheduleType,
    EpochType,
    InflationGovernor,
    InflationGovernorType,
    InflationRate,
    InflationRateType,
    InflationReward,
    InflationRewardType,
    LargestAccounts,
    LargestAccountsType,
    ProgramAccount,
    ProgramAccountType,
    PubKeyIdentity,
    PubKeyIdentityType,
    RecentPerformanceSamples,
    RecentPerformanceSamplesType,
    RPCResponse,
    SignatureStatus,
    SignatureStatusType,
    Supply,
    SupplyType,
    TransactionElement,
    TransactionElementType,
    TransactionSignature,
    TransactionSignatureType,
)
from .publickey import PublicKey
from .transaction import Transaction
from .utils import RPCRequestError, validate_commitment
from .versioned import VersionedTransaction


class AsyncClient:
    """Asynchronous Solana JSON-RPC client.

    Use it as a context manager so the connection pool is closed::

        from solathon import AsyncClient, Keypair

        wallet = Keypair.from_file("~/.config/solana/id.json")
        async with AsyncClient("https://api.devnet.solana.com") as client:
            print(await client.get_sol_balance(wallet.public_key))
            signature = await client.transfer_sol(
                wallet, "B3Bh...A44ai", sol="0.01"
            )

    Results are typed models or plain values (``clean_response=True``, the
    default). :class:`solathon.Client` has the same methods without
    ``await``. High-level helpers: ``transfer_sol``, ``transfer_token``,
    ``send_instructions``, ``create_token``, ``mint_tokens``,
    ``get_sol_balance``, ``get_token_balance``, ``get_token_balances``,
    ``airdrop``. Every ``get_*`` method maps to the
    JSON-RPC method of the same name (``get_balance`` -> ``getBalance``).
    """

    def __init__(
        self,
        endpoint: str,
        local: bool = False,
        clean_response: bool = True,
        timeout: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        http2: bool = False,
        max_retries: int = 0,
        retry_backoff: float = 0.25,
    ) -> None:
        """
        Async Solana RPC client.

        Args:
            endpoint (str): The RPC endpoint URL.
            local (bool): Skip endpoint validation. Defaults to False.
            clean_response (bool): Whether to unwrap RPC responses. Defaults to True.
            timeout (float): Request timeout in seconds. Defaults to 30.0.
            http_client (httpx.AsyncClient | None): Optional caller-owned HTTPX client.
            headers (Mapping[str, str] | None): Extra HTTP headers.
            http2 (bool): Enable HTTP/2 multiplexing (requires ``solathon[http2]``).
            max_retries (int): Automatic retries on 429/5xx/transport errors.
            retry_backoff (float): Base exponential backoff in seconds.
        """
        if not local and not endpoint.startswith(("http://", "https://")):
            raise ValueError("Invalid RPC endpoint. Must be a valid HTTP/HTTPS URL.")
        self.http = AsyncHTTPClient(
            endpoint,
            timeout=timeout,
            client=http_client,
            headers=headers,
            http2=http2,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
        self.endpoint = endpoint
        self.clean_response = clean_response

    async def refresh_http(self) -> None:
        """Replace the owned connection pool and reset request ids."""
        await self.http.refresh()

    async def close(self) -> None:
        """Close the owned connection pool."""
        await self.http.close()

    async def __aenter__(self) -> AsyncClient:
        self.http._ensure_open()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    # ========================================================================
    # Account Methods
    # ========================================================================

    async def get_account_info(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
        encoding: str = "base64",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[AccountInfoType] | AccountInfo:
        """Returns all account info for the specified public key."""
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getAccountInfo", [str(public_key), config]
        )
        if self.clean_response:
            if response["value"] is None:
                raise RPCRequestError(f"Account details not found: {public_key}")
            account = AccountInfo(response["value"])
            account.context = response.get("context")
            return account
        return response

    async def get_balance(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int] | int:
        """Returns the lamport balance of the account."""
        params: list = [str(public_key)]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getBalance", params)
        if self.clean_response:
            return response["value"]
        return response

    async def get_multiple_accounts(
        self,
        pubkeys: list[PublicKey | str],
        commitment: Commitment | None = None,
        encoding: str = "base64",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[AccountInfoType | None]] | list[AccountInfo | None]:
        """Returns account info for a list of public keys."""
        if not 1 <= len(pubkeys) <= 100:
            raise ValueError("pubkeys must contain between 1 and 100 addresses")
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getMultipleAccounts", [[str(pubkey) for pubkey in pubkeys], config]
        )
        if self.clean_response:
            return [
                AccountInfo(account) if account is not None else None
                for account in response["value"]
            ]
        return response

    async def get_program_accounts(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
        filters: list[dict] | None = None,
        encoding: str = "base64",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
        with_context: bool | None = None,
        sort_results: bool | None = None,
    ) -> RPCResponse[list[ProgramAccountType]] | list[ProgramAccount] | dict[str, Any]:
        """Returns all accounts owned by the specified program.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if filters is not None:
            config["filters"] = filters
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if with_context is not None:
            config["withContext"] = with_context
        if sort_results is not None:
            config["sortResults"] = sort_results
        response = await self.build_and_send_request(
            "getProgramAccounts", [str(public_key), config]
        )
        if self.clean_response:
            if with_context:
                return response
            return [ProgramAccount(a) for a in response]
        return response

    async def get_largest_accounts(
        self,
        commitment: Commitment | None = None,
        filter: Literal["circulating", "nonCirculating"] | None = None,
        sort_results: bool | None = None,
    ) -> RPCResponse[list[LargestAccountsType]] | list[LargestAccounts]:
        """Returns the 20 largest accounts by lamport balance.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if filter:
            config["filter"] = filter
        if sort_results is not None:
            config["sortResults"] = sort_results
        response = await self.build_and_send_request(
            "getLargestAccounts",
            [config] if config else [None],
        )
        if self.clean_response:
            return [LargestAccounts(a) for a in response["value"]]
        return response

    async def get_minimum_balance_for_rent_exemption(
        self,
        acct_length: int | None = None,
        commitment: Commitment | None = None,
        *,
        data_length: int | None = None,
    ) -> RPCResponse[int] | int:
        """Returns minimum balance required to make account rent-exempt."""
        if acct_length is None:
            acct_length = data_length
        elif data_length is not None:
            raise TypeError("Pass acct_length or data_length, not both")
        if acct_length is None:
            raise TypeError("acct_length is required")
        params: list = [acct_length]
        if commitment:
            params.append(validate_commitment(commitment))
        return await self.build_and_send_request(
            "getMinimumBalanceForRentExemption", params
        )

    # ========================================================================
    # Block Methods
    # ========================================================================

    async def get_block(
        self,
        slot: int,
        commitment: Commitment | None = None,
        max_supported_transaction_version: int | None = 1,
        encoding: str | None = None,
        transaction_details: Literal["full", "accounts", "signatures", "none"]
        | None = None,
        rewards: bool | None = None,
    ) -> RPCResponse[BlockType] | Block | dict[str, Any] | None:
        """Returns identity and transaction info about a confirmed block."""
        config: dict[str, Any] = {}
        if max_supported_transaction_version is not None:
            config["maxSupportedTransactionVersion"] = max_supported_transaction_version
        if commitment:
            config.update(validate_commitment(commitment))
        if encoding is not None:
            config["encoding"] = encoding
        if transaction_details is not None:
            config["transactionDetails"] = transaction_details
        if rewards is not None:
            config["rewards"] = rewards
        response = await self.build_and_send_request("getBlock", [slot, config])
        if self.clean_response:
            if response is None:
                return None
            if encoding not in (
                None,
                "json",
                "jsonParsed",
            ) or transaction_details not in (
                None,
                "full",
            ):
                return response
            return Block(response)
        return response

    async def get_block_height(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int] | int:
        """Returns the current block height."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        return await self.build_and_send_request(
            "getBlockHeight", [config] if config else []
        )

    async def get_block_production(
        self,
        commitment: Commitment | None = None,
        identity: PublicKey | str | None = None,
        first_slot: int | None = None,
        last_slot: int | None = None,
    ) -> RPCResponse[BlockProductionType] | BlockProduction:
        """Returns recent block production information."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if identity is not None:
            config["identity"] = str(identity)
        if first_slot is not None or last_slot is not None:
            range_: dict[str, int] = {}
            if first_slot is not None:
                range_["firstSlot"] = first_slot
            if last_slot is not None:
                range_["lastSlot"] = last_slot
            config["range"] = range_
        response = await self.build_and_send_request(
            "getBlockProduction", [config] if config else []
        )
        if self.clean_response:
            production = BlockProduction(response["value"])
            production.context = response.get("context")
            return production
        return response

    async def get_block_commitment(
        self, block: int
    ) -> RPCResponse[BlockCommitmentType] | BlockCommitment:
        """Returns commitment for a particular block."""
        response = await self.build_and_send_request("getBlockCommitment", [block])
        if self.clean_response:
            return BlockCommitment(response)
        return response

    async def get_blocks(
        self,
        start_slot: int,
        end_slot: int | None = None,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[int]] | list[int]:
        """Returns a list of confirmed blocks between two slots."""
        params: list = [start_slot]
        if end_slot is not None:
            params.append(end_slot)
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            if end_slot is None:
                params.append(None)
            params.append(config)
        return await self.build_and_send_request("getBlocks", params)

    async def get_blocks_with_limit(
        self,
        start_slot: int,
        limit: int,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[int]] | list[int]:
        """Returns a list of confirmed blocks starting at the given slot."""
        if not 1 <= limit <= 500_000:
            raise ValueError("limit must be between 1 and 500000")
        params: list[Any] = [start_slot, limit]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        return await self.build_and_send_request("getBlocksWithLimit", params)

    async def get_block_time(self, block: int) -> RPCResponse[int | None] | int | None:
        """Returns the estimated production time of a block."""
        return await self.build_and_send_request("getBlockTime", [block])

    async def get_latest_blockhash(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[BlockHashType] | BlockHash:
        """Returns the latest blockhash."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getLatestBlockhash", [config] if config else []
        )
        if self.clean_response:
            blockhash = BlockHash(response["value"])
            blockhash.context = response.get("context")
            return blockhash
        return response

    async def is_blockhash_valid(
        self,
        blockhash: str,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[bool] | bool:
        """Returns whether a blockhash is still valid."""
        params: list = [blockhash]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("isBlockhashValid", params)
        if self.clean_response:
            return response["value"]
        return response

    # ========================================================================
    # Cluster Methods
    # ========================================================================

    async def get_cluster_nodes(
        self,
    ) -> RPCResponse[list[ClusterNodeType]] | list[ClusterNode]:
        """Returns information about all nodes participating in the cluster."""
        response = await self.build_and_send_request("getClusterNodes", [None])
        if self.clean_response:
            return [ClusterNode(n) for n in response]
        return response

    async def get_epoch_info(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[EpochType] | Epoch:
        """Returns information about the current epoch."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getEpochInfo", [config] if config else []
        )
        if self.clean_response:
            return Epoch(response)
        return response

    async def get_epoch_schedule(
        self,
    ) -> RPCResponse[EpochScheduleType] | EpochSchedule:
        """Returns the epoch schedule."""
        response = await self.build_and_send_request("getEpochSchedule", [None])
        if self.clean_response:
            return EpochSchedule(response)
        return response

    async def get_first_available_block(self) -> RPCResponse[int] | int:
        """Returns the slot of the lowest confirmed block."""
        return await self.build_and_send_request("getFirstAvailableBlock", [None])

    async def get_genesis_hash(self) -> RPCResponse[str] | str:
        """Returns the genesis hash."""
        return await self.build_and_send_request("getGenesisHash", [None])

    async def get_health(self) -> RPCResponse[Literal["ok"]] | Literal["ok"]:
        """Returns the current health of the node."""
        return await self.build_and_send_request("getHealth", [None])

    async def get_identity(
        self,
    ) -> RPCResponse[PubKeyIdentityType] | PubKeyIdentity:
        """Returns the identity pubkey of the current node."""
        response = await self.build_and_send_request("getIdentity", [None])
        if self.clean_response:
            return PubKeyIdentity(response)
        return response

    async def get_version(self) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns the current Solana version running on the node."""
        return await self.build_and_send_request("getVersion", [None])

    async def get_highest_snapshot_slot(
        self,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns the highest slot info that the node has snapshots for."""
        return await self.build_and_send_request("getHighestSnapshotSlot", [None])

    async def get_leader_schedule(
        self,
        slot: int | None = None,
        commitment: Commitment | None = None,
        identity: PublicKey | str | None = None,
        key_by_vote_account: bool | None = None,
    ) -> RPCResponse[dict[str, list[int]]] | dict[str, list[int]]:
        """Returns the leader schedule for an epoch."""
        params: list[Any] = [slot]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if identity is not None:
            config["identity"] = str(identity)
        if key_by_vote_account is not None:
            config["keyByVoteAccount"] = key_by_vote_account
        if config:
            params.append(config)
        return await self.build_and_send_request("getLeaderSchedule", params)

    async def get_max_retransmit_slot(self) -> RPCResponse[int] | int:
        """Returns the max slot seen from retransmit stage."""
        return await self.build_and_send_request("getMaxRetransmitSlot", [None])

    async def get_max_shred_insert_slot(self) -> RPCResponse[int] | int:
        """Returns the max slot seen from after shred insert."""
        return await self.build_and_send_request("getMaxShredInsertSlot", [None])

    async def get_ag_genesis_cert(self) -> RPCResponse[dict[str, Any] | None] | Any:
        """Returns the Alpenglow genesis certificate, or None before migration.

        Requires Agave 4.2 or newer.

        Returns:
            A dict with ``block`` (``slot`` and ``blockId`` bytes) and
            ``signature`` (BLS ``signature`` and ``bitmap`` bytes), or None if
            the cluster has not migrated to Alpenglow.

        Example::

            cert = await client.get_ag_genesis_cert()
            if cert is not None:
                print(cert["block"]["slot"])
        """
        return await self.build_and_send_request("getAgGenesisCert", [None])

    async def get_vat_active_set_rank_map(
        self,
        slot: int,
        identity: PublicKey | str | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any] | None:
        """Returns validator ranks and stakes for the epoch containing a slot.

        Requires Agave 4.5 or newer. Always reads finalized state.

        Args:
            slot (int): Any slot inside the epoch to look up.
            identity (PublicKey | str | None): Only return this validator.
            min_context_slot (int | None): Lowest slot the node may answer from.

        Returns:
            A dict with ``epoch``, ``totalStake`` and ``validators`` (each with
            ``rank``, ``votePubkey``, ``nodePubkey``, ``blsPubkeyCompressed``
            and ``stake``), or None if the node has no stakes for that epoch.

        Example::

            ranks = await client.get_vat_active_set_rank_map(await client.get_slot())
            if ranks is not None:
                print(ranks["validators"][0]["nodePubkey"])
        """
        params: list[Any] = [slot]
        config: dict[str, Any] = {}
        if identity is not None:
            config["identity"] = str(identity)
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getVatActiveSetRankMap", params)
        if self.clean_response:
            return response["value"]
        return response

    async def get_slot(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int | None] | int | None:
        """Returns the current slot."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        return await self.build_and_send_request("getSlot", [config] if config else [])

    async def get_slot_leader(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[str] | str:
        """Returns the current slot leader."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        return await self.build_and_send_request(
            "getSlotLeader", [config] if config else []
        )

    async def get_slot_leaders(
        self, start_slot: int, limit: int
    ) -> RPCResponse[list[str]] | list[str]:
        """Returns the slot leaders for a given slot range."""
        if not 1 <= limit <= 5_000:
            raise ValueError("limit must be between 1 and 5000")
        return await self.build_and_send_request("getSlotLeaders", [start_slot, limit])

    async def minimum_ledger_slot(self) -> RPCResponse[int] | int:
        """Returns the lowest slot that the node has info about in its ledger."""
        return await self.build_and_send_request("minimumLedgerSlot", [None])

    async def get_vote_accounts(
        self,
        commitment: Commitment | None = None,
        vote_public_key: PublicKey | str | None = None,
        keep_unstaked_delinquents: bool | None = None,
        delinquent_slot_distance: int | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns the account info and associated stake for all voting accounts."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if vote_public_key is not None:
            config["votePubkey"] = str(vote_public_key)
        if keep_unstaked_delinquents is not None:
            config["keepUnstakedDelinquents"] = keep_unstaked_delinquents
        if delinquent_slot_distance is not None:
            config["delinquentSlotDistance"] = delinquent_slot_distance
        return await self.build_and_send_request(
            "getVoteAccounts", [config] if config else []
        )

    # ========================================================================
    # Fee Methods
    # ========================================================================

    async def get_fee_for_message(
        self,
        message: str,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int | None] | int | None:
        """Returns the fee for a given message (base64-encoded)."""
        params: list = [message]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getFeeForMessage", params)
        if self.clean_response:
            return response["value"]
        return response

    async def get_recent_prioritization_fees(
        self, addresses: list[str] | None = None
    ) -> RPCResponse[list[dict[str, Any]]] | list[dict[str, Any]]:
        """Returns recent prioritization fees from recent blocks."""
        if addresses is not None and len(addresses) > 128:
            raise ValueError("addresses cannot contain more than 128 entries")
        params: list = []
        if addresses:
            params.append(addresses)
        return await self.build_and_send_request(
            "getRecentPrioritizationFees", params if params else [None]
        )

    # ========================================================================
    # Inflation Methods
    # ========================================================================

    async def get_inflation_governor(
        self, commitment: Commitment | None = None
    ) -> RPCResponse[InflationGovernorType] | InflationGovernor:
        """Returns the current inflation governor."""
        params: list = []
        if commitment:
            params.append(validate_commitment(commitment))
        response = await self.build_and_send_request(
            "getInflationGovernor", params if params else [None]
        )
        if self.clean_response:
            return InflationGovernor(response)
        return response

    async def get_inflation_rate(
        self,
    ) -> RPCResponse[InflationRateType] | InflationRate:
        """Returns the specific inflation values for the current epoch."""
        response = await self.build_and_send_request("getInflationRate", [None])
        if self.clean_response:
            return InflationRate(response)
        return response

    async def get_inflation_reward(
        self,
        addresses: list[str],
        commitment: Commitment | None = None,
        epoch: int | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[InflationRewardType | None]] | list[InflationReward | None]:
        """Returns the inflation / staking reward for a list of addresses."""
        if not 1 <= len(addresses) <= 100:
            raise ValueError("addresses must contain between 1 and 100 entries")
        params: list = [addresses]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if epoch is not None:
            config["epoch"] = epoch
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getInflationReward", params)
        if self.clean_response:
            return [
                InflationReward(reward) if reward is not None else None
                for reward in response
            ]
        return response

    # ========================================================================
    # Supply / Stake
    # ========================================================================

    async def get_supply(
        self,
        commitment: Commitment | None = None,
        exclude_non_circulating_accounts_list: bool = False,
    ) -> RPCResponse[SupplyType] | Supply:
        """Returns information about the current supply.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        config["excludeNonCirculatingAccountsList"] = (
            exclude_non_circulating_accounts_list
        )
        response = await self.build_and_send_request(
            "getSupply", [config] if config else []
        )
        if self.clean_response:
            supply = Supply(response["value"])
            supply.context = response.get("context")
            return supply
        return response

    async def get_stake_minimum_delegation(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int] | int:
        """Returns the stake minimum delegation in lamports."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getStakeMinimumDelegation", [config] if config else []
        )
        if self.clean_response:
            return response["value"]
        return response

    # ========================================================================
    # Token Methods
    # ========================================================================

    async def get_token_accounts_by_owner(
        self,
        public_key: str | PublicKey,
        commitment: Commitment | None = None,
        *,
        mint_id: str | PublicKey | None = None,
        program_id: str | PublicKey | None = None,
        encoding: str = "jsonParsed",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[ProgramAccountType]] | list[ProgramAccount]:
        """Returns all SPL Token accounts by owner.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        if (mint_id is None) == (program_id is None):
            raise ValueError("Pass exactly one of mint_id or program_id")
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getTokenAccountsByOwner",
            [
                str(public_key),
                {"mint": str(mint_id)}
                if mint_id is not None
                else {"programId": str(program_id)},
                config,
            ],
        )
        if self.clean_response:
            return [ProgramAccount(a) for a in response["value"]]
        return response

    async def get_token_accounts_by_delegate(
        self,
        delegate: str | PublicKey,
        commitment: Commitment | None = None,
        *,
        mint_id: str | PublicKey | None = None,
        program_id: str | PublicKey | None = None,
        encoding: str = "jsonParsed",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[ProgramAccountType]] | list[ProgramAccount]:
        """Returns all SPL Token accounts approved by a delegate.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        if (mint_id is None) == (program_id is None):
            raise ValueError("Pass exactly one of mint_id or program_id")
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getTokenAccountsByDelegate",
            [
                str(delegate),
                {"mint": str(mint_id)}
                if mint_id is not None
                else {"programId": str(program_id)},
                config,
            ],
        )
        if self.clean_response:
            return [ProgramAccount(a) for a in response["value"]]
        return response

    async def get_all_token_accounts_by_owner(
        self,
        public_key: str | PublicKey,
        commitment: Commitment | None = None,
        encoding: str = "jsonParsed",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
    ) -> list[ProgramAccount] | list[RPCResponse]:
        """Return owner accounts from both Token and Token-2022 in one batch.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot

        responses = await self.send_batch(
            [
                (
                    "getTokenAccountsByOwner",
                    [str(public_key), {"programId": str(program_id)}, config],
                )
                for program_id in token_program_ids()
            ]
        )
        if not self.clean_response:
            return responses
        return [
            ProgramAccount(account)
            for result in responses
            for account in result["value"]
        ]

    async def get_token_account_balance(
        self,
        token_account: str | PublicKey,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse:
        """Returns the token balance of an SPL Token account."""
        params: list = [str(token_account)]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getTokenAccountBalance", params)
        if self.clean_response:
            return response["value"]
        return response

    async def get_token_supply(
        self,
        mint: str | PublicKey,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns the total supply of an SPL Token."""
        params: list = [str(mint)]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getTokenSupply", params)
        if self.clean_response:
            return response["value"]
        return response

    async def get_token_largest_accounts(
        self,
        mint: str | PublicKey,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[dict[str, Any]]] | list[dict[str, Any]]:
        """Returns the 20 largest accounts for an SPL Token.

        Validators running Agave 5.0+ no longer serve this method, so it needs
        an RPC provider or indexer endpoint that does.
        """
        params: list = [str(mint)]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getTokenLargestAccounts", params)
        if self.clean_response:
            return response["value"]
        return response

    # ========================================================================
    # Digital Asset Standard (DAS) Methods
    # ========================================================================

    async def get_asset(
        self,
        asset_id: PublicKey | str,
        options: dict[str, Any] | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns metadata and ownership of an NFT, compressed NFT or token.

        This is a provider (DAS) method. Helius, Triton, QuickNode and others
        serve it, but a plain validator or the public endpoints do not.

        Args:
            asset_id (PublicKey | str): Asset id, usually the mint address.
            options (dict | None): Provider display flags such as
                ``{"showFungible": True}``.

        Returns:
            The asset dict, with keys such as ``id``, ``interface``,
            ``content``, ``ownership`` and ``compression``.

        Example::

            asset = await client.get_asset("F9Lw3ki3hJ7PF9HQXsBzoY8GyE6sPoEZZdXJBsTTD2rk")
            print(asset["ownership"]["owner"])
        """
        params: dict[str, Any] = {"id": str(asset_id)}
        if options is not None:
            params["options"] = options
        return await self.build_and_send_request("getAsset", params)

    async def get_assets_by_owner(
        self,
        owner: PublicKey | str,
        page: int | None = 1,
        limit: int = 1000,
        *,
        before: str | None = None,
        after: str | None = None,
        sort_by: dict[str, str] | None = None,
        options: dict[str, Any] | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns one page of the assets owned by a wallet.

        This is a provider (DAS) method. Helius, Triton, QuickNode and others
        serve it, but a plain validator or the public endpoints do not.

        Args:
            owner (PublicKey | str): Wallet address.
            page (int | None): Page number, starting at 1. Ignored when
                ``before`` or ``after`` is given.
            limit (int): Assets per page, from 1 to 1000.
            before (str | None): Cursor for paging backwards.
            after (str | None): Cursor for paging forwards.
            sort_by (dict | None): For example
                ``{"sortBy": "created", "sortDirection": "asc"}``.
            options (dict | None): Provider display flags such as
                ``{"showFungible": True}``.

        Returns:
            A dict with ``items`` (asset dicts), ``total``, ``limit`` and paging
            fields.

        Example::

            result = await client.get_assets_by_owner(wallet, page=1, limit=100)
            for asset in result["items"]:
                print(asset["id"])
        """
        if not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        params: dict[str, Any] = {"ownerAddress": str(owner), "limit": limit}
        if before is not None:
            params["before"] = before
        if after is not None:
            params["after"] = after
        if page is not None and before is None and after is None:
            params["page"] = page
        if sort_by is not None:
            params["sortBy"] = sort_by
        if options is not None:
            params["options"] = options
        return await self.build_and_send_request("getAssetsByOwner", params)

    async def search_assets(
        self, **params: Any
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns assets that match every given filter.

        This is a provider (DAS) method. Helius, Triton, QuickNode and others
        serve it, but a plain validator or the public endpoints do not.

        Args:
            **params: Filters with their DAS (camelCase) names, such as
                ``ownerAddress``, ``tokenType``, ``grouping``, ``creatorAddress``,
                ``compressed``, ``page`` and ``limit``.

        Returns:
            The provider's result dict, with matches under ``items``.

        Example::

            result = await client.search_assets(
                ownerAddress=wallet, tokenType="all", page=1, limit=50
            )
        """
        return await self.build_and_send_request("searchAssets", params)

    async def get_asset_proof(
        self, asset_id: PublicKey | str
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Returns the Merkle proof needed to transfer or burn a compressed NFT.

        This is a provider (DAS) method. Helius, Triton, QuickNode and others
        serve it, but a plain validator or the public endpoints do not.

        Args:
            asset_id (PublicKey | str): Compressed NFT asset id.

        Returns:
            A dict with ``root``, ``proof``, ``node_index``, ``leaf`` and
            ``tree_id``.

        Example::

            proof = await client.get_asset_proof(asset_id)
            print(proof["root"], len(proof["proof"]))
        """
        return await self.build_and_send_request("getAssetProof", {"id": str(asset_id)})

    # ========================================================================
    # Transaction Methods
    # ========================================================================

    async def get_transaction(
        self,
        signature: str,
        commitment: Commitment | None = None,
        max_supported_transaction_version: int | None = 1,
        encoding: str = "json",
        min_context_slot: int | None = None,
    ) -> (
        RPCResponse[TransactionElementType | None]
        | TransactionElement
        | dict[str, Any]
        | None
    ):
        """Returns transaction details for a confirmed transaction."""
        config: dict[str, Any] = {"encoding": encoding}
        if max_supported_transaction_version is not None:
            config["maxSupportedTransactionVersion"] = max_supported_transaction_version
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        response = await self.build_and_send_request(
            "getTransaction", [signature, config]
        )
        if self.clean_response:
            if response is None:
                return None
            if encoding not in ("json", "jsonParsed"):
                return response
            return TransactionElement(response)
        return response

    async def get_transaction_count(
        self,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[int] | int:
        """Returns the current transaction count from the ledger."""
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        return await self.build_and_send_request(
            "getTransactionCount", [config] if config else []
        )

    async def get_signatures_for_address(
        self,
        acct_address: str,
        limit: int | None = None,
        before: str | None = None,
        until: str | None = None,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[TransactionSignatureType]] | list[TransactionSignature]:
        """Returns signatures for confirmed transactions involving an address."""
        if limit is not None and not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        params: list = [acct_address]
        options: dict[str, Any] = {}
        if limit is not None:
            options["limit"] = limit
        if before is not None:
            options["before"] = before
        if until is not None:
            options["until"] = until
        if commitment:
            options.update(validate_commitment(commitment))
        if min_context_slot is not None:
            options["minContextSlot"] = min_context_slot
        if options:
            params.append(options)
        response = await self.build_and_send_request("getSignaturesForAddress", params)
        if self.clean_response:
            return [TransactionSignature(s) for s in response]
        return response

    async def get_signature_statuses(
        self,
        transaction_sigs: list[str],
        search_transaction_history: bool = False,
        commitment: Commitment | None = None,
        min_context_slot: int | None = None,
    ) -> RPCResponse[list[SignatureStatusType | None]] | list[SignatureStatus | None]:
        """Returns the statuses of a list of signatures."""
        if not 1 <= len(transaction_sigs) <= 256:
            raise ValueError(
                "transaction_sigs must contain between 1 and 256 signatures"
            )
        params: list = [transaction_sigs]
        config: dict[str, Any] = {}
        if search_transaction_history:
            config["searchTransactionHistory"] = True
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if config:
            params.append(config)
        response = await self.build_and_send_request("getSignatureStatuses", params)
        if self.clean_response:
            return [
                SignatureStatus(status) if status is not None else None
                for status in response["value"]
            ]
        return response

    async def confirm_transaction(
        self,
        signature: str,
        commitment: Commitment = "finalized",
        last_valid_block_height: int | None = None,
        timeout: float | None = 30.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Wait until a signature reaches commitment or its blockhash expires."""
        validate_commitment(commitment)
        validate_confirmation_polling(timeout, poll_interval, last_valid_block_height)
        deadline = None if timeout is None else time.monotonic() + timeout
        failures = 0

        while True:
            delay = poll_interval
            try:
                status = await self._poll_confirmation(
                    signature, commitment, last_valid_block_height
                )
                if status is not None:
                    return status
                failures = 0
            except Exception as error:
                failures += 1
                delay = poll_failure_delay(signature, error, failures, poll_interval)

            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise timeout_error(signature)
                delay = min(delay, remaining)
            await asyncio.sleep(delay)

    async def _poll_confirmation(
        self,
        signature: str,
        commitment: Commitment,
        last_valid_block_height: int | None,
    ) -> dict[str, Any] | None:
        """Return the status once commitment is reached, or None to keep waiting."""
        with malformed_status_guard():
            statuses = await self.get_signature_statuses(
                [signature], search_transaction_history=True
            )
        status = signature_status_payload(statuses, self.clean_response)
        if confirmation_reached(signature, status, commitment):
            return status
        if has_landed(status) or last_valid_block_height is None:
            return None  # A transaction already in a block cannot expire.

        # A provisional fork can pass the height while the final chain has not.
        block_height = block_height_value(
            await self.get_block_height("finalized"), self.clean_response
        )
        if block_height <= last_valid_block_height:
            return None

        # It may have landed between the status and block height requests.
        with malformed_status_guard():
            statuses = await self.get_signature_statuses(
                [signature], search_transaction_history=True
            )
        status = signature_status_payload(statuses, self.clean_response)
        if confirmation_reached(signature, status, commitment):
            return status
        if has_landed(status):
            return None
        raise expired_error(signature, block_height, last_valid_block_height)

    async def get_recent_performance_samples(
        self, limit: int | None = None
    ) -> (
        RPCResponse[list[RecentPerformanceSamplesType]] | list[RecentPerformanceSamples]
    ):
        """Returns a list of recent performance samples."""
        if limit is not None and not 1 <= limit <= 720:
            raise ValueError("limit must be between 1 and 720")
        params: list = [limit] if limit is not None else [None]
        response = await self.build_and_send_request(
            "getRecentPerformanceSamples", params
        )
        if self.clean_response:
            return [RecentPerformanceSamples(s) for s in response]
        return response

    async def simulate_transaction(
        self,
        transaction: str | bytes | Transaction | VersionedTransaction,
        sig_verify: bool = False,
        commitment: Commitment | None = None,
        replace_recent_blockhash: bool = False,
        min_context_slot: int | None = None,
        inner_instructions: bool = False,
        accounts: dict[str, Any] | None = None,
        inner_instructions_encoding: Literal["json", "jsonParsed"] | None = None,
    ) -> RPCResponse[dict[str, Any]] | dict[str, Any]:
        """Simulates sending a transaction (base64-encoded).

        A blockhash filled in for the simulation is removed again afterwards.
        ``inner_instructions_encoding`` needs Agave 4.5 or newer.
        """
        if sig_verify and replace_recent_blockhash:
            raise ValueError(
                "sig_verify and replace_recent_blockhash cannot both be enabled"
            )
        config: dict[str, Any] = {
            "encoding": "base64",
            "sigVerify": sig_verify,
            "replaceRecentBlockhash": replace_recent_blockhash,
            "innerInstructions": inner_instructions,
        }
        if commitment:
            config.update(validate_commitment(commitment))
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        if accounts is not None:
            config["accounts"] = accounts
        if inner_instructions_encoding is not None:
            config["innerInstructionsEncoding"] = inner_instructions_encoding
        if isinstance(transaction, (Transaction, VersionedTransaction)):
            original = transaction
            fill_blockhash = needs_blockhash(transaction)
            if fill_blockhash:
                if replace_recent_blockhash:
                    original.recent_blockhash = DEFAULT_BLOCKHASH
                else:
                    latest = await self.get_latest_blockhash()
                    original.recent_blockhash = latest_blockhash_value(
                        latest, self.clean_response
                    )[0]
            try:
                if sig_verify:
                    original.sign()
                if isinstance(original, Transaction):
                    transaction = original.serialize(
                        require_all_signatures=sig_verify,
                        verify_signatures=sig_verify,
                    )
                else:
                    transaction = original.serialize(require_all_signatures=sig_verify)
            finally:
                if fill_blockhash:
                    original.recent_blockhash = None
        response = await self.build_and_send_request(
            "simulateTransaction",
            [transaction, config],
        )
        if self.clean_response:
            return response["value"]
        return response

    # ========================================================================
    # Action Methods
    # ========================================================================

    async def request_airdrop(
        self,
        public_key: PublicKey | str,
        lamports: int,
        commitment: Commitment | None = None,
        recent_blockhash: str | None = None,
    ) -> RPCResponse[str] | str:
        """Requests an airdrop of lamports to the specified public key."""
        params: list = [str(public_key), lamports]
        config: dict[str, Any] = {}
        if commitment:
            config.update(validate_commitment(commitment))
        if recent_blockhash is not None:
            config["recentBlockhash"] = recent_blockhash
        if config:
            params.append(config)
        return await self.build_and_send_request("requestAirdrop", params)

    async def send_transaction(
        self,
        transaction: Transaction | VersionedTransaction,
        options: dict | None = None,
    ) -> RPCResponse[str] | str:
        """Signs and sends a transaction to the network."""
        recent_blockhash = transaction.recent_blockhash
        if needs_blockhash(transaction):
            blockhash_resp = await self.get_latest_blockhash()
            recent_blockhash = latest_blockhash_value(
                blockhash_resp, self.clean_response
            )[0]

        if options is None:
            options = {"encoding": "base64"}

        if isinstance(transaction, Transaction):
            transaction.recent_blockhash = recent_blockhash
        transaction.sign()
        return await self.send_raw_transaction(transaction.serialize(), options)

    async def send_and_confirm_transaction(
        self,
        transaction: Transaction | VersionedTransaction,
        options: dict | None = None,
        commitment: Commitment = "finalized",
        last_valid_block_height: int | None = None,
        timeout: float | None = None,
        poll_interval: float = 0.5,
    ) -> str:
        """Sign and send once, then wait for confirmation or expiration.

        Durable-nonce transactions do not have a last-valid block height, so
        callers must give them a finite timeout and no height. This includes any
        pre-blockhashed transaction that starts with ``AdvanceNonceAccount``.
        Other pre-blockhashed transactions must provide the matching
        ``last_valid_block_height``.

        Invalid arguments raise ``ValueError`` before anything is sent, and a
        definite rejection by the node raises its ``RPCRequestError``. If the
        response to the send is lost or ambiguous, confirmation continues with the
        locally computed signature. Later errors carry that signature as
        ``error.signature``: check it before sending again.
        """
        validate_send_and_confirm(
            transaction,
            options,
            commitment,
            last_valid_block_height,
            timeout,
            poll_interval,
        )
        fetched_min_context_slot: int | None = None
        if needs_blockhash(transaction):
            latest = await self.get_latest_blockhash(commitment)
            blockhash, last_valid_block_height = latest_blockhash_value(
                latest, self.clean_response
            )
            if last_valid_block_height is None:
                raise RPCRequestError(
                    "getLatestBlockhash did not return lastValidBlockHeight"
                )
            transaction.recent_blockhash = blockhash
            fetched_min_context_slot = response_context_slot(
                latest, self.clean_response
            )

        transaction.sign()
        serialized = transaction.serialize()
        send_options: dict[str, Any] = {"preflightCommitment": commitment}
        if fetched_min_context_slot is not None:
            send_options["minContextSlot"] = fetched_min_context_slot
        send_options = {
            key: value for key, value in send_options.items() if value is not None
        }
        send_options.update(options or {})
        signature = first_signature(serialized)
        submit_error: Exception | None = None
        try:
            response = await self.send_raw_transaction(serialized, send_options)
            returned = transaction_signature_value(response, self.clean_response)
        except Exception as error:
            if not submission_outcome_unknown(error, self.http.max_retries):
                raise
            submit_error = error
        else:
            check_returned_signature(signature, returned)
        try:
            await self.confirm_transaction(
                signature,
                commitment=commitment,
                last_valid_block_height=last_valid_block_height,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        except TransactionStatusError as error:
            if submit_error is not None:
                raise error from submit_error
            raise
        except Exception as error:
            raise unknown_outcome_error(signature, error) from error
        return signature

    async def send_raw_transaction(
        self,
        transaction: bytes,
        options: dict | None = None,
    ) -> RPCResponse[str] | str:
        """Send an already signed, serialized transaction and return its signature."""
        options = {"encoding": "base64", **(options or {})}
        validate_raw_options(options)
        return await self.build_and_send_request(
            "sendTransaction",
            [transaction, options],
        )

    # ========================================================================
    # Internal
    # ========================================================================

    async def build_and_send_request(
        self, method: str, params: list[Any] | dict[str, Any] | None = None
    ) -> Any:
        """Compatibility spelling; delegates to the original async API name."""
        return await self.build_and_send_request_async(method, params)

    async def build_and_send_request_async(
        self, method: str, params: list[Any] | dict[str, Any] | None = None
    ) -> Any:
        """Build and send one JSON-RPC request."""
        data: dict[str, Any] = self.http.build_data(method=method, params=params)
        res = await self.http.send(data)
        return unwrap_method_result(method, res) if self.clean_response else res

    async def send_batch(
        self,
        requests: list[tuple[str, list[Any] | dict[str, Any] | None]],
    ) -> list[Any]:
        """Send several RPC calls in one HTTP request, in request order.

        With ``clean_response`` the first failed call raises and the other
        results are lost. Use ``clean_response=False`` to handle each one.
        """
        batch = [
            self.http.build_data(method=method, params=params)
            for method, params in requests
        ]
        responses = await self.http.send_batch(batch)
        ordered = order_batch_responses(batch, responses)
        if self.clean_response:
            return [
                unwrap_method_result(request["method"], response)
                for request, response in zip(batch, ordered, strict=True)
            ]
        return ordered

    # ========================================================================
    # High-Level SDK Helpers
    # ========================================================================

    async def send_instructions(
        self,
        instructions: Sequence[Instruction],
        signers: Keypair | Sequence[Keypair],
        *,
        fee_payer: Keypair | None = None,
        compute_unit_limit: int | Literal["auto"] | None = "auto",
        priority_fee: int | Literal["auto"] | None = None,
        max_priority_fee: int = 1_000_000,
        lookup_tables: Sequence[AddressLookupTableAccount] = (),
        commitment: Commitment = "confirmed",
        skip_preflight: bool = False,
        timeout: float | None = 90.0,
        on_signature: Callable[[str], None] | None = None,
    ) -> str:
        """Build, size, sign, send and confirm a transaction in one call.

        This is the recommended way to land instructions. It fetches a fresh
        blockhash, simulates to set the compute-unit limit (raising
        :class:`solathon.SimulationError` with program logs before anything is
        sent if the transaction would fail), signs once, sends, and
        rebroadcasts the same signed bytes until the signature reaches
        ``commitment`` or the blockhash expires. It never signs a second
        transaction, so one call can pay at most once.

        Two calls with identical instructions made within the same blockhash
        produce the same transaction, which the cluster runs once. To make
        two equal payments distinct, give each its own memo.

        Args:
            instructions: Instructions to run, in order.
            signers: Every keypair that must sign. The first one pays the fee
                unless ``fee_payer`` is given.
            fee_payer: Keypair that pays fees, if it is not ``signers[0]``.
            compute_unit_limit: ``"auto"`` (simulate and add 10%), an explicit
                limit, or ``None`` to use the cluster default.
            priority_fee: Price in micro-lamports per compute unit, ``"auto"``
                (75th percentile of recent fees on the accounts written), or
                ``None`` for no priority fee. The fee paid is this price times
                the compute-unit limit.
            max_priority_fee: Upper bound, in micro-lamports per compute
                unit, applied to ``priority_fee="auto"``.
            lookup_tables: Address lookup tables; when given, a v0 transaction
                is built instead of a legacy one.
            commitment: Level to wait for: ``"confirmed"`` (about a second)
                or ``"finalized"``.
            skip_preflight: Skip the node's own preflight simulation.
            timeout: Seconds allowed for the whole call, or ``None`` to wait
                until the blockhash expires.
            on_signature: Called with the signature after signing and before
                anything is sent. Store it if a crash or cancellation must
                never lose track of a payment.

        Returns:
            The transaction signature (base58).

        Raises:
            SimulationError: The transaction would fail; it was not sent.
            TransactionFailedError: It was included in a block and failed.
            TransactionExpiredError: Its blockhash expired and the node has
                no record of it.
            TransactionOutcomeUnknownError: It was sent but could not be
                confirmed (timeout or repeated RPC errors). Check
                ``error.signature`` before sending again.

        Example:
            >>> from solathon.core.instructions import create_memo
            >>> signature = await client.send_instructions(
            ...     [create_memo("hello", [wallet.public_key])], [wallet]
            ... )
        """
        return await _actions.run_plan_async(
            self,
            _actions.send_instructions_plan(
                instructions,
                signers,
                fee_payer=fee_payer,
                compute_unit_limit=compute_unit_limit,
                priority_fee=priority_fee,
                max_priority_fee=max_priority_fee,
                lookup_tables=lookup_tables,
                commitment=commitment,
                skip_preflight=skip_preflight,
                timeout=timeout,
                on_signature=on_signature,
            ),
        )

    async def transfer_sol(
        self,
        sender: Keypair,
        recipient: PublicKey | str,
        *,
        sol: Decimal | int | float | str | None = None,
        lamports: int | None = None,
        memo: str | None = None,
        priority_fee: int | Literal["auto"] | None = None,
        commitment: Commitment = "confirmed",
        timeout: float | None = 90.0,
        on_signature: Callable[[str], None] | None = None,
    ) -> str:
        """Send SOL and wait for confirmation.

        Pass the amount as exactly one of ``sol`` (whole SOL) or ``lamports``
        (integer base units, 1 SOL = 1,000,000,000 lamports). The amount is
        keyword-only so the unit can never be confused.

        Args:
            sender: Keypair that pays and signs.
            recipient: Destination address (``PublicKey`` or base58 string).
            sol: Amount in SOL, e.g. ``"0.25"`` or ``Decimal("0.25")``.
            lamports: Amount in lamports.
            memo: Optional memo text recorded with the transfer. Also makes
                otherwise identical payments distinct.
            priority_fee: See :meth:`send_instructions`.
            commitment: Level to wait for.
            timeout: Seconds allowed for the whole call.
            on_signature: See :meth:`send_instructions`.

        Returns:
            The transaction signature (base58).

        Raises:
            SimulationError, TransactionFailedError, TransactionExpiredError,
            TransactionOutcomeUnknownError: See :meth:`send_instructions`.

        Example:
            >>> signature = await client.transfer_sol(wallet, recipient, sol="0.01")
        """
        return await _actions.run_plan_async(
            self,
            _actions.transfer_sol_plan(
                sender,
                recipient,
                sol=sol,
                lamports=lamports,
                memo=memo,
                priority_fee=priority_fee,
                commitment=commitment,
                timeout=timeout,
                on_signature=on_signature,
            ),
        )

    async def transfer_token(
        self,
        sender: Keypair,
        recipient: PublicKey | str,
        mint: PublicKey | str,
        *,
        amount: Decimal | int | float | str | None = None,
        base_units: int | None = None,
        create_recipient_account: bool = True,
        allow_owner_off_curve: bool = False,
        memo: str | None = None,
        priority_fee: int | Literal["auto"] | None = None,
        commitment: Commitment = "confirmed",
        timeout: float | None = 90.0,
        on_signature: Callable[[str], None] | None = None,
    ) -> str:
        """Send an SPL Token or Token-2022 token and wait for confirmation.

        The mint's program (classic or Token-2022) and decimals are read from
        the chain, both associated token accounts are derived, the recipient's
        account is created if it does not exist, and the sender's balance is
        checked before anything is signed.

        ``amount`` is what leaves the sender. A Token-2022 mint with a
        transfer fee withholds its fee from that, so the recipient receives
        slightly less (``solathon.token.calculate_transfer_fee`` gives the
        fee).

        Args:
            sender: Keypair that owns the tokens, pays fees and signs.
            recipient: The recipient's wallet address. An existing token
                account for the same mint is also accepted. Anything else
                owned by a token program is refused.
            mint: The token's mint address.
            amount: Amount in whole tokens, e.g. ``"2.5"`` (converted exactly
                using the mint's decimals). Mints with the scaled UI amount
                or interest-bearing extension need ``base_units`` instead.
            base_units: Amount in raw integer units instead of ``amount``.
            create_recipient_account: Create the recipient's associated token
                account when missing (the sender pays its rent).
            allow_owner_off_curve: Allow a recipient that is a
                program-derived address. Off by default because such an
                address is usually a token account passed by mistake.
            memo: Optional memo text recorded with the transfer.
            priority_fee: See :meth:`send_instructions`.
            commitment: Level to wait for.
            timeout: Seconds allowed for the whole call.
            on_signature: See :meth:`send_instructions`.

        Returns:
            The transaction signature (base58).

        Raises:
            ValueError: Unknown mint, insufficient balance, a frozen or
                reassigned account, a non-transferable mint, or a recipient
                that is not a wallet. Raised before anything is signed.
            SimulationError, TransactionFailedError, TransactionExpiredError,
            TransactionOutcomeUnknownError: See :meth:`send_instructions`.

        Example:
            >>> usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
            >>> signature = await client.transfer_token(
            ...     wallet, recipient, usdc, amount="2.5"
            ... )
        """
        return await _actions.run_plan_async(
            self,
            _actions.transfer_token_plan(
                sender,
                recipient,
                mint,
                amount=amount,
                base_units=base_units,
                create_recipient_account=create_recipient_account,
                allow_owner_off_curve=allow_owner_off_curve,
                memo=memo,
                priority_fee=priority_fee,
                commitment=commitment,
                timeout=timeout,
                on_signature=on_signature,
            ),
        )

    async def create_token(
        self,
        payer: Keypair,
        *,
        decimals: int,
        mint: Keypair | None = None,
        mint_authority: PublicKey | str | Keypair | None = None,
        freeze_authority: PublicKey | str | Keypair | None = None,
        token_2022: bool = False,
        name: str | None = None,
        symbol: str | None = None,
        uri: str = "",
        transfer_fee_basis_points: int | None = None,
        max_transfer_fee: int | None = None,
        priority_fee: int | Literal["auto"] | None = None,
        commitment: Commitment = "confirmed",
        timeout: float | None = 90.0,
        on_signature: Callable[[str], None] | None = None,
    ) -> CreatedToken:
        """Create a new token (mint) and wait for confirmation.

        Rent, account size and instruction order are handled for you. A plain
        call makes a classic SPL token. Passing ``name`` and ``symbol``, a
        transfer fee, or ``token_2022=True`` makes a Token-2022 token, with
        the name and symbol stored on chain in the mint itself.

        Args:
            payer: Keypair that pays rent and fees.
            decimals: Decimal places, 0 to 9 (6 is common for currencies).
            mint: Keypair whose address becomes the mint; random by default.
            mint_authority: Who may mint. Defaults to ``payer``. Must be a
                ``Keypair`` when ``name`` is given, because it signs.
            freeze_authority: Who may freeze accounts; ``None`` for nobody.
            token_2022: Use the Token-2022 program without extensions.
            name: Token name (stored on chain; Token-2022).
            symbol: Ticker symbol.
            uri: Link to a JSON metadata file (image, description).
            transfer_fee_basis_points: Fee on every transfer, 100 = 1%.
            max_transfer_fee: Cap on that fee per transfer, in base units.
            priority_fee: See :meth:`send_instructions`.
            commitment: Level to wait for.
            timeout: Seconds allowed for the whole call.
            on_signature: See :meth:`send_instructions`.

        Returns:
            :class:`solathon.CreatedToken` with ``mint`` and ``signature``.

        Example:
            >>> token = await client.create_token(
            ...     wallet, decimals=6, name="Example", symbol="EXM"
            ... )
            >>> await client.mint_tokens(wallet, token.mint, amount="1000")
        """
        return await _actions.run_plan_async(
            self,
            _actions.create_token_plan(
                payer,
                decimals=decimals,
                mint=mint,
                mint_authority=mint_authority,
                freeze_authority=freeze_authority,
                token_2022=token_2022,
                name=name,
                symbol=symbol,
                uri=uri,
                transfer_fee_basis_points=transfer_fee_basis_points,
                max_transfer_fee=max_transfer_fee,
                priority_fee=priority_fee,
                commitment=commitment,
                timeout=timeout,
                on_signature=on_signature,
            ),
        )

    async def mint_tokens(
        self,
        authority: Keypair,
        mint: PublicKey | str,
        recipient: PublicKey | str | Keypair | None = None,
        *,
        amount: Decimal | int | float | str | None = None,
        base_units: int | None = None,
        allow_owner_off_curve: bool = False,
        memo: str | None = None,
        priority_fee: int | Literal["auto"] | None = None,
        commitment: Commitment = "confirmed",
        timeout: float | None = 90.0,
        on_signature: Callable[[str], None] | None = None,
    ) -> str:
        """Mint new tokens to a wallet and wait for confirmation.

        Reads the mint's program and decimals, checks that ``authority`` is
        its mint authority, and creates the recipient's associated token
        account when it does not exist.

        Args:
            authority: The mint authority's keypair; it also pays the fee.
            mint: The token's mint address.
            recipient: Wallet to receive the tokens. Defaults to
                ``authority``'s own wallet.
            amount: Amount in whole tokens, e.g. ``"1000"``. Mints with the
                scaled UI amount or interest-bearing extension need
                ``base_units`` instead.
            base_units: Amount in raw integer units instead of ``amount``.
            allow_owner_off_curve: Allow a program-derived recipient.
            memo: Optional memo text. Also makes otherwise identical mints
                distinct.
            priority_fee: See :meth:`send_instructions`.
            commitment: Level to wait for.
            timeout: Seconds allowed for the whole call.
            on_signature: See :meth:`send_instructions`.

        Returns:
            The transaction signature (base58).

        Example:
            >>> signature = await client.mint_tokens(wallet, mint, amount="1000")
        """
        return await _actions.run_plan_async(
            self,
            _actions.mint_tokens_plan(
                authority,
                mint,
                recipient,
                amount=amount,
                base_units=base_units,
                allow_owner_off_curve=allow_owner_off_curve,
                memo=memo,
                priority_fee=priority_fee,
                commitment=commitment,
                timeout=timeout,
                on_signature=on_signature,
            ),
        )

    async def airdrop(
        self,
        recipient: PublicKey | str | Keypair,
        *,
        sol: Decimal | int | float | str | None = None,
        lamports: int | None = None,
        commitment: Commitment = "confirmed",
        timeout: float = 60.0,
    ) -> str:
        """Request test SOL and wait until it arrives.

        Works on devnet, testnet and local validators only. Unlike
        :meth:`request_airdrop`, this returns after the funds are usable.
        The public devnet faucet is rate limited and often refuses requests.

        Args:
            recipient: Address (or keypair) to fund.
            sol: Amount in SOL, e.g. ``1``.
            lamports: Amount in lamports instead of ``sol``.
            commitment: Level to wait for.
            timeout: Seconds to wait for the airdrop transaction.

        Returns:
            The airdrop transaction signature (base58).

        Example:
            >>> await client.airdrop(wallet.public_key, sol=1)
        """
        return await _actions.run_plan_async(
            self,
            _actions.airdrop_plan(
                recipient,
                sol=sol,
                lamports=lamports,
                commitment=commitment,
                timeout=timeout,
            ),
        )

    async def get_sol_balance(
        self,
        owner: PublicKey | str | Keypair,
        commitment: Commitment | None = "confirmed",
    ) -> Decimal:
        """Return an account's balance in SOL as an exact ``Decimal``.

        :meth:`get_balance` returns the same balance in integer lamports.
        Reads at ``confirmed`` by default, so funds that arrived a second ago
        are included.

        Example:
            >>> await client.get_sol_balance("B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai")
            Decimal('1.500000000')
        """
        return await _actions.run_plan_async(
            self, _actions.sol_balance_plan(owner, commitment)
        )

    async def get_token_balance(
        self,
        owner: PublicKey | str | Keypair,
        mint: PublicKey | str,
        commitment: Commitment | None = "confirmed",
    ) -> TokenBalance:
        """Return a wallet's balance of one token (its associated token account).

        Works for classic SPL Token and Token-2022 mints. A wallet that has no
        account for the mint gets a zero balance with ``exists=False`` instead
        of an error.

        Returns:
            :class:`solathon.TokenBalance` with ``amount`` (base units),
            ``decimals`` and ``ui_amount`` (exact ``Decimal``).

        Example:
            >>> balance = await client.get_token_balance(wallet.public_key, usdc)
            >>> balance.ui_amount
            Decimal('12.500000')
        """
        return await _actions.run_plan_async(
            self, _actions.token_balance_plan(owner, mint, commitment)
        )

    async def get_token_balances(
        self,
        owner: PublicKey | str | Keypair,
        commitment: Commitment | None = "confirmed",
        *,
        include_zero: bool = False,
    ) -> list[TokenBalance]:
        """Return every token a wallet holds, across SPL Token and Token-2022.

        Uses ``getTokenAccountsByOwner``, which validators running Agave 5.0+
        no longer serve: use an RPC provider endpoint, or
        :meth:`get_token_balance` for known mints.

        Args:
            owner: Wallet address.
            commitment: Commitment to read at (``confirmed`` by default).
            include_zero: Also return empty token accounts.

        Example:
            >>> for balance in await client.get_token_balances(wallet.public_key):
            ...     print(balance.mint, balance.ui_amount_string)
        """
        return await _actions.run_plan_async(
            self,
            _actions.token_balances_plan(owner, commitment, include_zero=include_zero),
        )

    async def is_connected(self) -> bool:
        """Return True if the RPC endpoint responds healthy."""
        try:
            res = await self.get_health()
            if not self.clean_response and isinstance(res, dict):
                return res.get("result") == "ok"
            return res == "ok"
        except Exception:
            return False

    async def get_multiple_accounts_batched(
        self,
        pubkeys: Sequence[PublicKey | str],
        *,
        commitment: Commitment | None = None,
        encoding: str = "base64",
        data_slice: dict[str, int] | None = None,
        min_context_slot: int | None = None,
        chunk_size: int = 100,
    ) -> list[AccountInfo | None]:
        """Fetch an arbitrary number of accounts across batched 100-key RPC calls."""
        if not 1 <= chunk_size <= 100:
            raise ValueError("chunk_size must be between 1 and 100")
        keys = [str(pk) for pk in pubkeys]
        if not keys:
            return []
        config: dict[str, Any] = {"encoding": encoding}
        if commitment:
            config.update(validate_commitment(commitment))
        if data_slice is not None:
            config["dataSlice"] = data_slice
        if min_context_slot is not None:
            config["minContextSlot"] = min_context_slot
        requests: list[tuple[str, list[Any] | dict[str, Any] | None]] = [
            ("getMultipleAccounts", [keys[i : i + chunk_size], config])
            for i in range(0, len(keys), chunk_size)
        ]
        batch_size = accounts_requests_per_batch(chunk_size)
        batch_results: list[Any] = []
        for start in range(0, len(requests), batch_size):
            batch_results.extend(
                await self.send_batch(requests[start : start + batch_size])
            )
        accounts: list[AccountInfo | None] = []
        for entry in batch_results:
            payload = entry if self.clean_response else unwrap_rpc_envelope(entry)
            for acct in payload["value"]:
                accounts.append(AccountInfo(acct) if acct is not None else None)
        return accounts

    async def get_address_lookup_table(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
    ) -> AddressLookupTableAccount | None:
        """Fetch and decode an on-chain Address Lookup Table account."""
        from .versioned import AddressLookupTableAccount

        config: dict[str, Any] = {"encoding": "base64"}
        if commitment:
            config.update(validate_commitment(commitment))
        raw = await self.build_and_send_request(
            "getAccountInfo", [str(public_key), config]
        )
        payload = raw if self.clean_response else unwrap_rpc_envelope(raw)
        value = payload.get("value")
        if value is None:
            return None
        info = AccountInfo(value)
        return AddressLookupTableAccount.from_account_data(
            public_key, info.decoded_data
        )

    async def get_nonce_account(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
    ) -> NonceAccount | None:
        """Fetch and decode an on-chain durable nonce account."""
        from .core.instructions import NonceAccount

        config: dict[str, Any] = {"encoding": "base64"}
        if commitment:
            config.update(validate_commitment(commitment))
        raw = await self.build_and_send_request(
            "getAccountInfo", [str(public_key), config]
        )
        payload = raw if self.clean_response else unwrap_rpc_envelope(raw)
        value = payload.get("value")
        if value is None:
            return None
        info = AccountInfo(value)
        return NonceAccount.from_account_data(info.decoded_data)

    async def get_token_mint(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
    ) -> TokenMint | None:
        """Fetch and decode an SPL Token or Token-2022 mint account."""
        from .token import parse_mint

        config: dict[str, Any] = {"encoding": "base64"}
        if commitment:
            config.update(validate_commitment(commitment))
        raw = await self.build_and_send_request(
            "getAccountInfo", [str(public_key), config]
        )
        payload = raw if self.clean_response else unwrap_rpc_envelope(raw)
        value = payload.get("value")
        if value is None:
            return None
        info = AccountInfo(value)
        return parse_mint(info.decoded_data, program_id=info.owner)

    async def get_token_account(
        self,
        public_key: PublicKey | str,
        commitment: Commitment | None = None,
    ) -> TokenAccount | None:
        """Fetch and decode an SPL Token or Token-2022 token account."""
        from .token import parse_token_account

        config: dict[str, Any] = {"encoding": "base64"}
        if commitment:
            config.update(validate_commitment(commitment))
        raw = await self.build_and_send_request(
            "getAccountInfo", [str(public_key), config]
        )
        payload = raw if self.clean_response else unwrap_rpc_envelope(raw)
        value = payload.get("value")
        if value is None:
            return None
        info = AccountInfo(value)
        return parse_token_account(info.decoded_data, program_id=info.owner)

    async def estimate_compute_units(
        self,
        transaction: Transaction | VersionedTransaction,
        *,
        margin: float = 1.1,
        commitment: Commitment | None = None,
    ) -> int:
        """Simulate a transaction and return recommended compute units with safety margin."""
        if margin < 1.0:
            raise ValueError("margin must be >= 1.0")
        sim = await self.simulate_transaction(
            transaction,
            sig_verify=False,
            replace_recent_blockhash=True,
            commitment=commitment,
        )
        value = sim if self.clean_response else unwrap_rpc_envelope(sim)["value"]
        if value.get("err") is not None:
            raise RPCRequestError(
                f"Simulation failed while estimating compute units: {value['err']}",
                data=value,
            )
        units = value.get("unitsConsumed")
        if units is None:
            raise RPCRequestError(
                "Simulation response did not report unitsConsumed",
                data=value,
            )
        return max(1, int(math.ceil(units * margin)))

    async def estimate_priority_fee(
        self,
        accounts: Sequence[PublicKey | str] | None = None,
        *,
        percentile: int = 75,
        min_fee: int = 0,
    ) -> int:
        """Estimate a priority fee (micro-lamports per CU) from recent cluster samples."""
        if not 0 <= percentile <= 100:
            raise ValueError("percentile must be between 0 and 100")
        raw = await self.get_recent_prioritization_fees(
            list(accounts) if accounts is not None else None
        )
        entries = raw if self.clean_response else unwrap_rpc_envelope(raw)
        fees = sorted(
            entry["prioritizationFee"]
            for entry in entries
            if isinstance(entry, dict) and "prioritizationFee" in entry
        )
        if not fees:
            return min_fee
        idx = min(len(fees) - 1, int(round((percentile / 100.0) * (len(fees) - 1))))
        return max(min_fee, int(fees[idx]))
