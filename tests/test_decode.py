"""Tests for solathon.decode. None of them uses the network.

``MAINNET`` holds real transactions. Their expected instructions were checked
against the ``jsonParsed`` output of a mainnet RPC node. ``JS_VECTORS`` holds
instructions built by ``@solana/spl-token``, ``@solana/spl-token-metadata``,
``@solana/spl-token-group`` and ``@solana/web3.js``.
"""

from __future__ import annotations

import base64
import inspect
import json
import random

import pytest

from solathon import Keypair, PublicKey, Transaction
from solathon import token as tk
from solathon.core import compute_budget as cb
from solathon.core import instructions as sysix
from solathon.core.base58 import b58encode_str
from solathon.core.instructions import AccountMeta, Instruction
from solathon.core.layouts import SYSVAR_CLOCK_ID, SYSVAR_STAKE_HISTORY_ID
from solathon.decode import (
    MEMO_V4_PROGRAM_ID,
    UnresolvedAccount,
    balance_changes,
    decode_instruction,
    decode_transaction,
)
from solathon.programs import address_lookup_table as alt
from solathon.programs import stake
from solathon.versioned import (
    AddressLookupTableAccount,
    MessageV0,
    MessageV1,
    TransactionConfig,
    VersionedTransaction,
)

MAINNET = json.loads(
    r"""{
"v0_lookup":{"version":0,"transaction":["AYicJ33wi6jetkAVaNNXj8Jo6dmlBCKLSwQhHv+crkE/vEgyKgx+mUbWKbzWheBSlXLLK1D0oYmFtfYvHbxdvAWAAQAHDbL5EKIcyHNiRRU4xE2hUPlI+HjuJ3K3KPWPx5kLB5S4BIo+CMO0lb4X9FQn2JvsW4DH4mlcGGTXZ0PbOb7TRtZvSu2FRXa5qd5cXwi9eWxRvPXL2lKmZgI0YUoe4ORQInaPKKOjsvtS81pYp+WLWVxEx3jtASz3Gqb5wjZwDGQnnqdo/t9kTIqum44hiK3Qa8VQ+/cWyCK5zmPHeD2VLh/80UHpgyyvEK2RdJXKDycbWyk81HAn6nNwB+1A6zmgvQMGRm/lIRcy/+ytunLDm+e8jOW7xfcSayxDmzpAAAAABoFO1Mr2ihdGcv2shgMaY+hOoV76HUS3IpP229sAFlAGodgXkTdUKpg0N73+KnqyVX9TXIp4citopJ3AAAAAAAan1RcYx3TJKFZjmGkdXraLXrijm0ttXHNVWyEAAAAABqfVFxk1hND+7ZuzQx0TIGvlRCgbV7hWbMU3X/QAAABU5Z4kwFGooUp7HpeX8OEs36dJAhZlMZWmpRKm8WZgK4yXJY9OJInxuz0QKRSODYMLWhOZ2v8QhASOe9jb6fhZz+V92zIqucrrXbr53f0EPDBx/0OyrsyVzlczqQ3OmLcEBgAFAqCGAQAGAAkDIE4AAAAAAAAMBgACAAUNDgEBBwwBCwACBAADBQkKCA4RGlZDGQAAAAAAq/QgAAAAAAABZHu91ZhSBFO2slsg8Vbo7wJPwxXxPsBIv2IdTD5e1FUAAgsM","base64"],"meta":{"err":null,"fee":7000,"preBalances":[137253649,2719416388,754475,2039282,28966395283840,3976883626,1,153141440,1141440,1169280,114979200,13446884230,3389712899,1,326409566],"postBalances":[139428253,2719416388,754475,2039282,28966393102236,3976883626,1,153141440,1141440,1169280,114979200,13446884230,3389712899,1,326409566],"loadedAddresses":{"readonly":["11111111111111111111111111111111","TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"],"writable":[]},"innerInstructions":[{"index":3,"instructions":[{"programIdIndex":14,"accounts":[2,5,0],"data":"7Yj81sfvAaiT"},{"programIdIndex":14,"accounts":[2,5,3,0],"data":"hdZHDPtY1zvM6"},{"programIdIndex":8,"accounts":[4,0,9,10,11],"data":"5Nvj7etybdpdnZHy"}]}],"preTokenBalances":[{"accountIndex":2,"mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","owner":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","uiTokenAmount":{"amount":"1655638","decimals":9}},{"accountIndex":3,"mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","owner":"GSyXx6WRm2o6Qu4RWxTH17swLZKpTKQdQTS2uGcus1NF","uiTokenAmount":{"amount":"300372913775","decimals":9}}],"postTokenBalances":[{"accountIndex":2,"mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","owner":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","uiTokenAmount":{"amount":"0","decimals":9}},{"accountIndex":3,"mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","owner":"GSyXx6WRm2o6Qu4RWxTH17swLZKpTKQdQTS2uGcus1NF","uiTokenAmount":{"amount":"300372915431","decimals":9}}]},"expected":{"instructions":[["compute-budget","set_compute_unit_limit",{"units":100000},{}],["compute-budget","set_compute_unit_price",{"micro_lamports":20000},{}],["associated-token","create_idempotent",{},{"payer":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","associated_token_account":"8VSXDcYn6rRvfbn1iMxfviPPNZXgmxiVMKFUJbxYogvd","owner":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","system_program":"11111111111111111111111111111111","token_program":"TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}],["unknown","unknown",{},{}]],"inner":{"3":[["spl-token","burn",{"amount":1653982},{"account":"8VSXDcYn6rRvfbn1iMxfviPPNZXgmxiVMKFUJbxYogvd","mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","owner":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP"}],["spl-token","transfer_checked",{"amount":1656,"decimals":9},{"source":"8VSXDcYn6rRvfbn1iMxfviPPNZXgmxiVMKFUJbxYogvd","mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","destination":"8yoigZfzZ1nNaadumY9uPVD118225UYHTDpmjpr2nrSa","authority":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP"}],["stake","withdraw_stake",{"lamports":2181604},{"stake_account":"BgKUXdS29YcHCFrPm5M8oLHiTzZaMDjsebggjoaQ6KFL","destination":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","clock_sysvar":"SysvarC1ock11111111111111111111111111111111","stake_history_sysvar":"SysvarStakeHistory1111111111111111111111111","withdraw_authority":"6iQKfEyhr3bZMotVkW6beNZz5CPAkiwvgV2CTje9pVSS"}]]},"fee_payer":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","priority_fee_lamports":2000,"compute_unit_limit":100000,"compute_unit_price":20000,"balance_changes":{"sol":{"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP":2174604,"BgKUXdS29YcHCFrPm5M8oLHiTzZaMDjsebggjoaQ6KFL":-2181604},"tokens":[{"owner":"D3dqyzK5uhg9p5woSM354wYET1neFHHVDhrmRKLNmpxP","mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","amount":-1655638,"decimals":9,"ui_amount":"-0.001655638"},{"owner":"GSyXx6WRm2o6Qu4RWxTH17swLZKpTKQdQTS2uGcus1NF","mint":"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn","amount":1656,"decimals":9,"ui_amount":"0.000001656"}]}}},
"legacy_stake":{"version":"legacy","transaction":["Adog6yNyK7x7cqbBKb0ISmbH27NzoGI2lsYq9khSbBoULSMFMsKize3ZLOUdCh239qdqzU6lkX8RMKHndXAwjgoBAAgKETU/fyWTeUbOTG6KLqlMcejICSFUWcQDFBVO4pWOPwPP936jla3pQ0Q4Ne6WfHFwppbWhreNGR7OabJX4HHfMQMGRm/lIRcy/+ytunLDm+e8jOW7xfcSayxDmzpAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGodgXkTdUKpg0N73+KnqyVX9TXIp4citopJ3AAAAAAAan1RcZLFxRIYzJTD1K8X9Y2u4Im6H9ROPb2YoAAAAABnxbwDclrmRHiqqdvXTsME+8kwLe4eexosjxowd6oGEGp9UXGMd0yShWY5hpHV62i164o5tLbVxzVVshAAAAAAan1RcZNYTQ/u2bs0MdEyBr5UQoG1e4VmzFN1/0AAAABqHYF6UCBQtoB5Hmzm24jh5bcVD2H8Z5Ck600QAAAAC3QtAfTcVmcsu3gAo6eAakvwZmykTXKlZUmUrvZyAerQUCAAkDMFcFAAAAAAACAAUCHI4AAAMCAAFkAwAAABE1P38lk3lGzkxuii6pTHHoyAkhVFnEAxQVTuKVjj8DCAAAAAAAAABzdGFrZTo1MTh3QncAAAAAyAAAAAAAAAAGodgXkTdUKpg0N73+KnqyVX9TXIp4citopJ3AAAAAAAQCAQV0AAAAABE1P38lk3lGzkxuii6pTHHoyAkhVFnEAxQVTuKVjj8DETU/fyWTeUbOTG6KLqlMcejICSFUWcQDFBVO4pWOPwMAAAAAAAAAAAAAAAAAAAAAETU/fyWTeUbOTG6KLqlMcejICSFUWcQDFBVO4pWOPwMEBgEGBwgJAAQCAAAA","base64"],"meta":{"err":null,"fee":17733,"preBalances":[3041551735,0,1,1,1141440,1009200,4200762200,1169280,114979200,960480],"postBalances":[1040689402,2000844600,1,1,1141440,1009200,4200762200,1169280,114979200,960480],"loadedAddresses":{"readonly":[],"writable":[]},"innerInstructions":[],"preTokenBalances":[],"postTokenBalances":[]},"expected":{"instructions":[["compute-budget","set_compute_unit_price",{"micro_lamports":350000},{}],["compute-budget","set_compute_unit_limit",{"units":36380},{}],["system","create_account_with_seed",{"base":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga","seed":"stake:51","lamports":2000844600,"space":200,"owner":"Stake11111111111111111111111111111111111111"},{"source":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga","new_account":"EzpHBXBTY84QUUfsV142ndkmbWh6pg8XiWyS59MJkUcp"}],["stake","initialize_stake",{"staker":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga","withdrawer":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga","lockup_unix_timestamp":0,"lockup_epoch":0,"lockup_custodian":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga"},{"stake_account":"EzpHBXBTY84QUUfsV142ndkmbWh6pg8XiWyS59MJkUcp","rent_sysvar":"SysvarRent111111111111111111111111111111111"}],["stake","delegate_stake",{},{"stake_account":"EzpHBXBTY84QUUfsV142ndkmbWh6pg8XiWyS59MJkUcp","vote_account":"SKRuTecmFDZHjs2DxRTJNEK7m7hunKGTWJiaZ3tMVVA","clock_sysvar":"SysvarC1ock11111111111111111111111111111111","stake_history_sysvar":"SysvarStakeHistory1111111111111111111111111","stake_config_account":"StakeConfig11111111111111111111111111111111","stake_authority":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga"}]],"inner":{},"fee_payer":"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga","priority_fee_lamports":12733,"compute_unit_limit":36380,"compute_unit_price":350000,"balance_changes":{"sol":{"2AB2Nhnwf7MVVxnDab1HnXTs4N2QT3iF4Lgpo9pUDGga":-2000862333,"EzpHBXBTY84QUUfsV142ndkmbWh6pg8XiWyS59MJkUcp":2000844600},"tokens":[]}}},
"v1_token_transfer":{"version":1,"transaction":["gQEABwwAAACj36Gla1jBS+EQEESVfZaoh/TheFDG8q7yP3V12X8f4AMRD2sbxilt6cfaTGT5iwUHctJbINg2dBbo++KTp+8j7F4hzppgiVI4SUMwQPF+Zs/bPpndLMNA4JJmJZ65usCMIEGGKACs5uxo+3HBtvCs2940J2ua1D30M8+C/grQbpjeUPPaiiZRnAr+W6XtahVNYcB3kTRQYt6/J6mYwZrc5xVzad1ci2vg6djk6QTXU7o7QYnjiymosB/UDAbQUYoObJEQYZt70qtFVm9aQi4nWpnB3YJxtU4x0XxjOh2Etpop04e1Gi5oL51aqPeVhGbWyHAPETADGpVdJY08NOi+AH7gtshaZLN8DX/HS+htmyo+EHQEMXn/l9rYN3RbcCBTBuIv+3ira3D4UxuDEHfk7/ChoQaL0Q5QUBSKbGuwFC21+mBz3uock19urPwLtuHfzHZ6LJxgLofgrXpr6oNwEkoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAabiFf+q4GE+2h/Y0YYwDXaxDncGus7VZig8AAAAAABBt324ddloZPZy+FGzut5rBy0he1fWzeROoz1hX7/AKkG3fbh7nWP3hhCXbzkbM3athr8TYO5DSf+vfko2KGL/KXVyp4Ez121kLcUui/jLLFZEz/BwZK3Ilf9B9OcsEAexvp6877brTo9ZfNqq8l0MbG75MLS9uDkfKYCA0UvXWHqJ7fOWmzAmAO1K/q4osLgx+IBnAVPN8tyF4kKZmg209NGAQAAAAAEDg0YAA4DCAAODhYAAAYJAwcIAQULDwwNEHWdPGdCMaMA//////////8AAAAAAAAAAAAAA0x8gA/VVyX6AAYJAgQHCAEFCw8MChCdINq3Rx0Sk0sB9pH//9QSaWMAAAAAeIio9Jq/zX9D73u9qN8Dc/iMzNDkIiyajWgPR5z0UYwaNTVVRQ/ZPRarAPNdZrSS2oWxGwKAI0FYLvokn6XUCQ==","base64"],"meta":{"err":{"InstructionError":[2,{"Custom":1}]},"fee":5000,"preBalances":[553779492,3359706090,538175,775075,0,754475,4305400,1629289799,754475,26697600,1,1948774586418,326409566,75027702,1857402515,564857690633,5047000],"postBalances":[553774492,3359706090,538175,775075,0,754475,4305400,1629289799,754475,26697600,1,1948774586418,326409566,75027702,1857402515,564857690633,5047000],"loadedAddresses":{"readonly":[],"writable":[]},"innerInstructions":[{"index":0,"instructions":[{"programIdIndex":12,"accounts":[5,15,8,6],"data":"jGkTyfE8iJcdT"},{"programIdIndex":12,"accounts":[1,11,7,6],"data":"gJ2FLRhaSgbJY"}]},{"index":2,"instructions":[{"programIdIndex":10,"accounts":[0,4],"data":"111171Yuryb2Y7WjUr3hUPzEKsjXmWe2uvvNZzuzw9DbBC3z9VS1QwmFX5pkmDarAb9TSD"},{"programIdIndex":12,"accounts":[7,11,1,0],"data":"ioWjXSbdxBBzx"}]}],"preTokenBalances":[{"accountIndex":1,"mint":"So11111111111111111111111111111111111111112","owner":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm","uiTokenAmount":{"amount":"3358951615","decimals":9}},{"accountIndex":5,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm","uiTokenAmount":{"amount":"385564629","decimals":6}},{"accountIndex":7,"mint":"So11111111111111111111111111111111111111112","owner":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","uiTokenAmount":{"amount":"1628535324","decimals":9}},{"accountIndex":8,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","uiTokenAmount":{"amount":"1017567724","decimals":6}}],"postTokenBalances":[{"accountIndex":1,"mint":"So11111111111111111111111111111111111111112","owner":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm","uiTokenAmount":{"amount":"3358951615","decimals":9}},{"accountIndex":5,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm","uiTokenAmount":{"amount":"385564629","decimals":6}},{"accountIndex":7,"mint":"So11111111111111111111111111111111111111112","owner":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","uiTokenAmount":{"amount":"1628535324","decimals":9}},{"accountIndex":8,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","uiTokenAmount":{"amount":"1017567724","decimals":6}}]},"expected":{"instructions":[["unknown","unknown",{},{}],["unknown","unknown",{},{}],["unknown","unknown",{},{}]],"inner":{"0":[["spl-token","transfer_checked",{"amount":84146168,"decimals":6},{"source":"AmGc2PbV4Q9JmrJNvEc3PWWWxWsVKrWsiGyBDdbDuEUQ","mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","destination":"GDwaNxSvrSQqi4xZgBTaDUgf2jRbtdGCsLpRQkBdA4KE","authority":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm"}],["spl-token","transfer_checked",{"amount":15,"decimals":9},{"source":"3GyB92CumKemTWN6mniVp1c6oSKoy4vnSnRaytzokfDR","mint":"So11111111111111111111111111111111111111112","destination":"G8Byjc8uidMAwCbK6KgpwHriK89EK1Zbgmu2qST2VnDB","authority":"FEj3avcyKYx5WeFN67t3CwzApfDFW3ejuGWRrzikguJm"}]],"2":[["system","create_account",{"lamports":775075,"space":173,"owner":"CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"},{"source":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","new_account":"8mXWj6dwTnRjvBUMgDJoTsSdCYsyLDTCG2peKX9DLiif"}],["spl-token","transfer_checked",{"amount":1667830484,"decimals":9},{"source":"G8Byjc8uidMAwCbK6KgpwHriK89EK1Zbgmu2qST2VnDB","mint":"So11111111111111111111111111111111111111112","destination":"3GyB92CumKemTWN6mniVp1c6oSKoy4vnSnRaytzokfDR","authority":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR"}]]},"fee_payer":"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR","priority_fee_lamports":0,"compute_unit_limit":83667,"compute_unit_price":null,"balance_changes":{"sol":{"23Bqt3cZxMJff4H9pdoG7qQoL3UbeBmQvHLZAMZBxhcR":-5000},"tokens":[]}}},
"legacy_nonce":{"version":"legacy","transaction":["AkY/37BPseXEyr6w4o28vZ5E0Y7aBF+3Yc53v+g7DkVM+H6+lzWsbFglL4IhsA5R80fcNTjHql2/382rpQV7pg7gWzJ0qkuw11ZcTDhONCkOCYdEe5dlwfh6ZZtsTNVnofoDUsD5qeMxmDL3Sfg7LLTx4sQEnfUfbVSMChDVqTIBAgEDB1Yn+bt3AlLxLe1MSYqVk8kBre3CNZMVD8qqLk/EVSOryha/+yWS3ihSSiGhrp6o7V4IAQQWneno5Zm2D0aEsixkrv4wVCxD/JVo5MidonsJnXMmzCRyq6QSLaZfUx0mQs5fsHAbjslzvcTegvyyVwdZWoL9+sCZ6XQByYhfytaHBqfVFxksVo7gioRfc9KXiM8DXDFFshqzRNgGLqlAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAMGRm/lIRcy/+ytunLDm+e8jOW7xfcSayxDmzpAAAAA0ufRvDapPUcf/rHIkMKIF9AWuE+lanVHJjnmfTxD5MAEBQMCBAEEBAAAAAUCAAMMAgAAADY09gkAAAAABgAFAlgCAAAGAAkD+KEBAAAAAAA=","base64"],"meta":{"err":null,"fee":10065,"preBalances":[167140231,21855832430,1500000,1932509380592,42706560,1,1],"postBalances":[0,21855832430,1500000,1932676510758,42706560,1,1],"loadedAddresses":{"readonly":[],"writable":[]},"innerInstructions":[],"preTokenBalances":[],"postTokenBalances":[]},"expected":{"instructions":[["system","advance_nonce_account",{},{"nonce_account":"7n2Xzk2tTQwb3KyhyWWToyc2aJcBK2jCWnfhZQ5Mc1ZB","recent_blockhashes_sysvar":"SysvarRecentB1ockHashes11111111111111111111","nonce_authority":"EbsUZEFAU23Z2SgAymFtU2hADLiyNLzaPLKiJfvpKnE7"}],["system","transfer",{"lamports":167130166},{"source":"6oKRAJHzQwx4UDtGqay64Ny98QR4JssD2nPuobKAsrRx","destination":"EtbcbhHjcc7RsM4SxqsRKezJyZiwpeBguSXcYUJ6Brq4"}],["compute-budget","set_compute_unit_limit",{"units":600},{}],["compute-budget","set_compute_unit_price",{"micro_lamports":107000},{}]],"inner":{},"fee_payer":"6oKRAJHzQwx4UDtGqay64Ny98QR4JssD2nPuobKAsrRx","priority_fee_lamports":65,"compute_unit_limit":600,"compute_unit_price":107000,"balance_changes":{"sol":{"6oKRAJHzQwx4UDtGqay64Ny98QR4JssD2nPuobKAsrRx":-167140231,"EtbcbhHjcc7RsM4SxqsRKezJyZiwpeBguSXcYUJ6Brq4":167130166},"tokens":[]}}}
}"""
)

# name: [program, [[account, signer, writable]], data hex, args, accounts].
# A number n stands for the address made of 32 bytes n.
JS_VECTORS = json.loads(
    r"""{
"set_transfer_fee":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,false,false],[8,true,false],[9,true,false]],"1a057b00c801000000000000",{"transfer_fee_basis_points":123,"maximum_fee":456},{"mint":1,"transfer_fee_config_authority":2,"multisig_signers":[8,9]}],
"reallocate":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,true],["11111111111111111111111111111111",false,false],[3,true,false]],"1d08000b00",{"extension_types":[8,11]},{"account":1,"payer":2,"system_program":"11111111111111111111111111111111","owner":3}],
"update_metadata_pointer":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"27010303030303030303030303030303030303030303030303030303030303030303",{"metadata_address":3},{"mint":1,"authority":2}],
"initialize_group_pointer":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"280002020202020202020202020202020202020202020202020202020202020202020303030303030303030303030303030303030303030303030303030303030303",{"authority":2,"group_address":3},{"mint":1}],
"update_group_pointer":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"28010303030303030303030303030303030303030303030303030303030303030303",{"group_address":3},{"mint":1,"authority":2}],
"initialize_group_member_pointer":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"290002020202020202020202020202020202020202020202020202020202020202020303030303030303030303030303030303030303030303030303030303030303",{"authority":2,"member_address":3},{"mint":1}],
"update_group_member_pointer":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"29010303030303030303030303030303030303030303030303030303030303030303",{"member_address":3},{"mint":1,"authority":2}],
"update_transfer_hook":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"24010303030303030303030303030303030303030303030303030303030303030303",{"transfer_hook_program_id":3},{"mint":1,"authority":2}],
"initialize_scaled_ui_amount":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"2b000202020202020202020202020202020202020202020202020202020202020202000000000000f83f",{"authority":2,"multiplier":1.5},{"mint":1}],
"update_scaled_ui_amount_multiplier":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"2b01000000000000044000f1536500000000",{"multiplier":2.5,"effective_timestamp":1700000000},{"mint":1,"authority":2}],
"create_native_mint":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,true,true],["9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP",false,true],["11111111111111111111111111111111",false,false]],"1f",{},{"payer":1,"native_mint":"9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP","system_program":"11111111111111111111111111111111"}],
"amount_to_ui_amount":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,false]],"174d00000000000000",{"amount":77},{"mint":1}],
"ui_amount_to_amount":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,false]],"18312e3235",{"ui_amount":"1.25"},{"mint":1}],
"transfer_checked_with_fee":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,false,false],[3,false,true],[4,true,false]],"1a01e803000000000000060700000000000000",{"amount":1000,"decimals":6,"fee":7},{"source":1,"mint":2,"destination":3,"authority":4}],
"withdraw_withheld_tokens_from_accounts":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,false,true],[3,false,false],[8,true,false],[9,true,false],[5,false,true],[6,false,true]],"1a0302",{},{"mint":1,"destination":2,"withdraw_withheld_authority":3,"sources":[5,6],"multisig_signers":[8,9]}],
"harvest_withheld_tokens_to_mint":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[5,false,true],[6,false,true]],"1a04",{},{"mint":1,"sources":[5,6]}],
"initialize_transfer_fee_config":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"1a000102020202020202020202020202020202020202020202020202020202020202020032008813000000000000",{"transfer_fee_config_authority":2,"withdraw_withheld_authority":null,"transfer_fee_basis_points":50,"maximum_fee":5000},{"mint":1}],
"initialize_interest_bearing_mint":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"21000202020202020202020202020202020202020202020202020202020202020202fbff",{"rate_authority":2,"rate":-5},{"mint":1}],
"update_default_account_state":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"1c0102",{"state":2},{"mint":1,"freeze_authority":2}],
"initialize_pausable_config":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"2c000202020202020202020202020202020202020202020202020202020202020202",{"authority":2},{"mint":1}],
"pause_mint":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"2c01",{},{"mint":1,"authority":2}],
"resume_mint":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"2c02",{},{"mint":1,"authority":2}],
"enable_cpi_guard":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"2200",{},{"account":1,"owner":2}],
"disable_required_memo_transfers":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"1e01",{},{"account":1,"owner":2}],
"initialize_permanent_delegate":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true]],"230202020202020202020202020202020202020202020202020202020202020202",{"delegate":2},{"mint":1}],
"update_token_metadata_authority":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"d7e4a6e45464567b0000000000000000000000000000000000000000000000000000000000000000",{"new_authority":null},{"metadata":1,"current_authority":2}],
"emit_token_metadata":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,false]],"faa6b4fa0d0cb846010100000000000000010900000000000000",{"start":1,"end":9},{"metadata":1}],
"update_token_metadata_field":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"dde9312db5cadcc80305000000636f6c6f7203000000726564",{"field":"color","value":"red"},{"metadata":1,"update_authority":2}],
"remove_token_metadata_key":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"ea122038598d25b50105000000636f6c6f72",{"idempotent":true,"key":"color"},{"metadata":1,"update_authority":2}],
"initialize_token_group":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,false,false],[3,true,false]],"79716c273633000404040404040404040404040404040404040404040404040404040404040404040a00000000000000",{"update_authority":4,"max_size":10},{"group":1,"mint":2,"mint_authority":3}],
"update_token_group_max_size":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"6c25ab8ff81e126e0b00000000000000",{"max_size":11},{"group":1,"update_authority":2}],
"update_token_group_authority":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,true,false]],"a1695801edddd8cb0303030303030303030303030303030303030303030303030303030303030303",{"new_authority":3},{"group":1,"current_authority":2}],
"initialize_token_group_member":["TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",[[1,false,true],[2,false,false],[3,true,false],[4,false,true],[5,true,false]],"9820deb0dfed7486",{},{"member":1,"member_mint":2,"member_mint_authority":3,"group":4,"group_update_authority":5}],
"authorize_stake_with_seed":["Stake11111111111111111111111111111111111111",[[1,false,true],[2,true,false],["SysvarC1ock11111111111111111111111111111111",false,false],[5,true,false]],"080000000404040404040404040404040404040404040404040404040404040404040404010000000400000000000000736565640303030303030303030303030303030303030303030303030303030303030303",{"new_authority":4,"stake_authorize":1,"authority_seed":"seed","authority_owner":3},{"stake_account":1,"authority_base":2,"clock_sysvar":"SysvarC1ock11111111111111111111111111111111","custodian":5}],
"recover_nested":["ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",[[1,false,true],[2,false,false],[3,false,true],[4,false,true],[5,false,false],[6,true,true],["TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",false,false]],"02",{},{"nested_associated_account":1,"nested_token_mint":2,"destination_associated_account":3,"owner_associated_account":4,"owner_token_mint":5,"wallet_address":6,"token_program":"TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}]
}"""
)

BLOCKHASH = b58encode_str(bytes([9] * 32))
RNG = random.Random(20261226)
U64 = 2**64 - 1


def key(number: int) -> PublicKey:
    return PublicKey(bytes([number] * 32))


def new_key() -> PublicKey:
    return PublicKey(RNG.randbytes(32))


def u64() -> int:
    return RNG.choice([0, 1, U64, RNG.randrange(U64)])


def text() -> str:
    return "".join(RNG.choices("ab {}é☃", k=RNG.randrange(1, 9)))


# ---------------------------------------------------------------- round trips


def random_token_argument(name: str, optional: bool):
    if name in ("amount", "fee", "maximum_fee"):
        return u64()
    if name == "decimals":
        return RNG.randrange(256)
    if name == "transfer_fee_basis_points":
        return RNG.randrange(10_001)
    if name == "max_size":
        return u64()
    if name == "multiplier":
        return RNG.choice([1.0, 0.5, 1.25, 1e6])
    if name == "effective_timestamp":
        return RNG.randrange(-(2**63), 2**63)
    if name == "ui_amount":
        return str(RNG.randrange(10**6) / 100)
    if name in ("start", "end"):
        return RNG.choice([None, u64()])
    if name == "extensions":
        return RNG.sample(list(tk.TokenExtensionType), RNG.randrange(1, 5))
    if name == "rate":
        return RNG.randrange(-32768, 32768)
    if name == "authority_type":
        return RNG.choice(list(tk.AuthorityType))
    if name == "state":
        return RNG.choice(list(tk.TokenAccountState))
    if name in ("name", "symbol", "uri", "value", "key"):
        return text()
    if name == "field":
        return RNG.choice(["name", "symbol", "uri", "custom"])
    if name == "idempotent":
        return RNG.random() < 0.5
    if name == "multisig_signers":
        return [new_key() for _ in range(RNG.choice([0, 0, 1, 3, 11]))]
    if name in ("signers", "sources"):
        return [new_key() for _ in range(RNG.randrange(1, 12))]
    if name == "token_program_id":
        return RNG.choice([tk.TOKEN_PROGRAM_ID, tk.TOKEN_2022_PROGRAM_ID])
    if optional and RNG.random() < 0.4:
        return None
    return new_key()


TOKEN_BUILDERS = [
    name
    for name, function in inspect.getmembers(tk, inspect.isfunction)
    if function.__module__ == tk.__name__
    and inspect.signature(function).return_annotation == "Instruction"
    and function.__name__ == name
    and not name.startswith("_")
    and "associated" not in name
    and "nested" not in name
]


def test_every_token_builder_is_found():
    assert len(TOKEN_BUILDERS) >= 65


@pytest.mark.parametrize("name", TOKEN_BUILDERS)
def test_token_round_trip(name):
    builder = getattr(tk, name)
    for _ in range(40):
        arguments = {}
        for item in inspect.signature(builder).parameters.values():
            if item.name in ("rent_sysvar", "m"):
                continue
            if item.name == "extensions" and "transfer_checked" in name:
                continue
            optional = "None" in str(item.annotation)
            arguments[item.name] = random_token_argument(item.name, optional)
        if name == "initialize_multisig":
            arguments["m"] = RNG.randrange(1, len(arguments["signers"]) + 1)
            arguments["rent_sysvar"] = RNG.random() < 0.5
        instruction = builder(**arguments)
        decoded = decode_instruction(instruction)

        # These builders have a suffix because the plain name is a calculation.
        expected_name = name.removesuffix("_instruction")
        if name == "initialize_multisig" and not arguments.pop("rent_sysvar"):
            expected_name = "initialize_multisig2"
        program_id = arguments.pop("token_program_id", tk.TOKEN_2022_PROGRAM_ID)
        assert decoded.name == expected_name
        assert decoded.program_id == program_id
        assert decoded.program == (
            "spl-token" if program_id == tk.TOKEN_PROGRAM_ID else "token-2022"
        )
        if name == "initialize_token_metadata" and arguments["metadata"] is None:
            arguments["metadata"] = arguments["mint"]
        if name == "initialize_token_group" and arguments["group"] is None:
            arguments["group"] = arguments["mint"]
        if name == "initialize_token_group_member" and arguments["member"] is None:
            arguments["member"] = arguments["member_mint"]
        if "extensions" in arguments:
            arguments["extension_types"] = arguments.pop("extensions")
        if not arguments.get("multisig_signers"):
            arguments.pop("multisig_signers", None)
            assert "multisig_signers" not in decoded.accounts
        found = {**decoded.args, **decoded.accounts}
        for fixed in ("rent_sysvar", "system_program", "native_mint"):
            found.pop(fixed, None)
        assert found == arguments
        assert decoded.summary and json.dumps(decoded.to_dict())


def test_system_round_trip():
    for _ in range(40):
        a, b, c, owner = (new_key() for _ in range(4))
        lamports, space, seed = u64(), u64(), text()
        nonce = {"nonce_account": a}
        cases = [
            (
                sysix.create_account(a, b, lamports, space, owner),
                "create_account",
                {"lamports": lamports, "space": space, "owner": owner},
                {"source": a, "new_account": b},
            ),
            (
                sysix.create_account_with_seed(a, b, c, seed, lamports, space, owner),
                "create_account_with_seed",
                {
                    "base": c,
                    "seed": seed,
                    "lamports": lamports,
                    "space": space,
                    "owner": owner,
                },
                {"source": a, "new_account": b, "base_account": c},
            ),
            (
                sysix.assign(a, owner),
                "assign",
                {"owner": owner},
                {"account": a},
            ),
            (
                sysix.assign_with_seed(a, b, seed, owner),
                "assign_with_seed",
                {"base": b, "seed": seed, "owner": owner},
                {"account": a, "base_account": b},
            ),
            (
                sysix.transfer(a, b, lamports),
                "transfer",
                {"lamports": lamports},
                {"source": a, "destination": b},
            ),
            (
                sysix.transfer_with_seed(a, b, seed, owner, c, lamports),
                "transfer_with_seed",
                {"lamports": lamports, "from_seed": seed, "from_owner": owner},
                {"source": a, "base_account": b, "destination": c},
            ),
            (sysix.allocate(a, space), "allocate", {"space": space}, {"account": a}),
            (
                sysix.allocate_with_seed(a, b, seed, space, owner),
                "allocate_with_seed",
                {"base": b, "seed": seed, "space": space, "owner": owner},
                {"account": a, "base_account": b},
            ),
            (
                sysix.advance_nonce_account(a, b),
                "advance_nonce_account",
                {},
                {**nonce, "nonce_authority": b},
            ),
            (
                sysix.withdraw_nonce_account(a, b, c, lamports),
                "withdraw_nonce_account",
                {"lamports": lamports},
                {**nonce, "destination": b, "nonce_authority": c},
            ),
            (
                sysix.initialize_nonce_account(a, b),
                "initialize_nonce_account",
                {"nonce_authority": b},
                nonce,
            ),
            (
                sysix.authorize_nonce_account(a, b, c),
                "authorize_nonce_account",
                {"new_authority": c},
                {**nonce, "nonce_authority": b},
            ),
            (sysix.upgrade_nonce_account(a), "upgrade_nonce_account", {}, nonce),
            (
                sysix.create_account_allow_prefund(a, lamports, space, owner, b),
                "create_account_allow_prefund",
                {"lamports": lamports, "space": space, "owner": owner},
                {"new_account": a, "source": b},
            ),
            (
                sysix.create_account_allow_prefund(a, 0, space, owner),
                "create_account_allow_prefund",
                {"lamports": 0, "space": space, "owner": owner},
                {"new_account": a},
            ),
        ]
        check_cases("system", cases)


def check_cases(program, cases):
    for instruction, name, args, accounts in cases:
        decoded = decode_instruction(instruction)
        found = {
            role: value
            for role, value in decoded.accounts.items()
            if "sysvar" not in role and role not in ("stake_config_account",)
        }
        assert (decoded.program, decoded.name) == (program, name)
        assert decoded.args == args
        assert found == accounts
        assert [m.public_key for m in decoded.raw_accounts] == [
            m.public_key for m in instruction.keys
        ]
        assert decoded.data == instruction.data
        assert decoded.summary and json.dumps(decoded.to_dict())


def test_stake_round_trip():
    for _ in range(40):
        a, b, c, d = (new_key() for _ in range(4))
        lamports = u64()
        lockup = stake.Lockup(RNG.randrange(-(2**63), 2**63), u64(), d)
        kind = RNG.choice(list(stake.StakeAuthorize))
        account = {"stake_account": a}
        cases = [
            (
                stake.initialize_stake(a, stake.Authorized(b, c), lockup),
                "initialize_stake",
                {
                    "staker": b,
                    "withdrawer": c,
                    "lockup_unix_timestamp": lockup.unix_timestamp,
                    "lockup_epoch": lockup.epoch,
                    "lockup_custodian": d,
                },
                account,
            ),
            (
                stake.authorize_stake(a, b, c, kind),
                "authorize_stake",
                {"new_authority": c, "stake_authorize": kind},
                {**account, "authority": b},
            ),
            (
                stake.authorize_stake(a, b, c, kind, d),
                "authorize_stake",
                {"new_authority": c, "stake_authorize": kind},
                {**account, "authority": b, "custodian": d},
            ),
            (
                stake.delegate_stake(a, b, c),
                "delegate_stake",
                {},
                {**account, "stake_authority": b, "vote_account": c},
            ),
            (
                stake.split_stake(a, b, c, lamports),
                "split_stake",
                {"lamports": lamports},
                {**account, "stake_authority": b, "split_stake_account": c},
            ),
            (
                stake.withdraw_stake(a, b, c, lamports),
                "withdraw_stake",
                {"lamports": lamports},
                {**account, "withdraw_authority": b, "destination": c},
            ),
            (
                stake.withdraw_stake(a, b, c, lamports, d),
                "withdraw_stake",
                {"lamports": lamports},
                {
                    **account,
                    "withdraw_authority": b,
                    "destination": c,
                    "custodian": d,
                },
            ),
            (
                stake.deactivate_stake(a, b),
                "deactivate_stake",
                {},
                {**account, "stake_authority": b},
            ),
            (
                stake.merge_stake(a, b, c),
                "merge_stake",
                {},
                {"destination": a, "source": b, "stake_authority": c},
            ),
        ]
        check_cases("stake", cases)
        # Newer builders leave the sysvar accounts out.
        for instruction, name, args, accounts in cases:
            short = [m for m in instruction.keys if m.public_key in (a, b, c, d)]
            short_form = Instruction(short, instruction.program_id, instruction.data)
            check_cases("stake", [(short_form, name, args, accounts)])


def test_checked_stake_builders_round_trip():
    for _ in range(40):
        a, b, c, d, e = (new_key() for _ in range(5))
        lamports, seed = u64(), text()
        kind = RNG.choice(list(stake.StakeAuthorize))
        timestamp = RNG.choice([None, RNG.randrange(-(2**63), 2**63)])
        epoch = RNG.choice([None, u64()])
        custodian = RNG.choice([None, d])
        extra = {} if custodian is None else {"custodian": d}
        account = {"stake_account": a}
        seeded = {
            "stake_authorize": kind,
            "authority_seed": seed,
            "authority_owner": e,
        }
        lockup = {"lockup_unix_timestamp": timestamp, "lockup_epoch": epoch}
        moved = {"source": a, "destination": b, "stake_authority": c}
        cases = [
            (
                stake.initialize_stake_checked(a, stake.Authorized(b, c)),
                "initialize_stake_checked",
                {},
                {**account, "staker": b, "withdrawer": c},
            ),
            (
                stake.authorize_stake_checked(a, b, c, kind, custodian),
                "authorize_stake_checked",
                {"stake_authorize": kind},
                {**account, "authority": b, "new_authority": c, **extra},
            ),
            (
                stake.authorize_stake_with_seed(a, b, seed, e, c, kind, custodian),
                "authorize_stake_with_seed",
                {"new_authority": c, **seeded},
                {**account, "authority_base": b, **extra},
            ),
            (
                stake.authorize_stake_checked_with_seed(
                    a, b, seed, e, c, kind, custodian
                ),
                "authorize_stake_checked_with_seed",
                seeded,
                {**account, "authority_base": b, "new_authority": c, **extra},
            ),
            (
                stake.set_stake_lockup(
                    a,
                    b,
                    unix_timestamp=timestamp,
                    epoch=epoch,
                    new_custodian=custodian,
                ),
                "set_stake_lockup",
                {**lockup, "lockup_custodian": custodian},
                {**account, "authority": b},
            ),
            (
                stake.set_stake_lockup_checked(
                    a,
                    b,
                    unix_timestamp=timestamp,
                    epoch=epoch,
                    new_custodian=custodian,
                ),
                "set_stake_lockup_checked",
                lockup,
                {
                    **account,
                    "authority": b,
                    **({} if custodian is None else {"new_custodian": d}),
                },
            ),
            (
                stake.get_stake_minimum_delegation(),
                "get_stake_minimum_delegation",
                {},
                {},
            ),
            (
                stake.deactivate_delinquent_stake(a, b, c),
                "deactivate_delinquent_stake",
                {},
                {**account, "vote_account": b, "reference_vote_account": c},
            ),
            (
                stake.move_stake(a, b, c, lamports),
                "move_stake",
                {"lamports": lamports},
                moved,
            ),
            (
                stake.move_stake_lamports(a, b, c, lamports),
                "move_stake_lamports",
                {"lamports": lamports},
                moved,
            ),
        ]
        check_cases("stake", cases)


def test_recover_nested_with_two_token_programs():
    wallet, mint, nested_mint, signer = (new_key() for _ in range(4))
    for signers in ([], [signer]):
        instruction = tk.recover_nested_with_token_programs(
            wallet,
            mint,
            nested_mint,
            tk.TOKEN_PROGRAM_ID,
            tk.TOKEN_2022_PROGRAM_ID,
            multisig_signers=signers,
        )
        decoded = decode_instruction(instruction)
        assert decoded.name == "recover_nested"
        assert decoded.accounts["wallet_address"] == wallet
        assert decoded.accounts["owner_token_mint"] == mint
        assert decoded.accounts["nested_token_mint"] == nested_mint
        assert decoded.accounts["token_program"] == tk.TOKEN_PROGRAM_ID
        assert decoded.accounts["nested_token_program"] == tk.TOKEN_2022_PROGRAM_ID
        assert decoded.accounts.get("multisig_signers", []) == signers


def test_lookup_table_round_trip():
    for _ in range(20):
        authority, payer, other = new_key(), new_key(), new_key()
        slot = u64()
        create, table = alt.create_lookup_table(authority, payer, slot)
        _, bump = alt.derive_lookup_table_address(authority, slot)
        addresses = [new_key() for _ in range(RNG.randrange(1, 9))]
        base = {"lookup_table": table, "authority": authority}
        paid = {**base, "payer": payer, "system_program": PublicKey.default()}
        check_cases(
            "address-lookup-table",
            [
                (
                    create,
                    "create_lookup_table",
                    {"recent_slot": slot, "bump_seed": bump},
                    paid,
                ),
                (
                    alt.freeze_lookup_table(table, authority),
                    "freeze_lookup_table",
                    {},
                    base,
                ),
                (
                    alt.extend_lookup_table(table, authority, addresses),
                    "extend_lookup_table",
                    {"new_addresses": addresses},
                    base,
                ),
                (
                    alt.extend_lookup_table(table, authority, addresses, payer),
                    "extend_lookup_table",
                    {"new_addresses": addresses},
                    paid,
                ),
                (
                    alt.deactivate_lookup_table(table, authority),
                    "deactivate_lookup_table",
                    {},
                    base,
                ),
                (
                    alt.close_lookup_table(table, authority, other),
                    "close_lookup_table",
                    {},
                    {**base, "recipient": other},
                ),
            ],
        )


def test_associated_token_round_trip():
    payer, owner, mint = new_key(), new_key(), new_key()
    for program in (tk.TOKEN_PROGRAM_ID, tk.TOKEN_2022_PROGRAM_ID):
        accounts = {
            "payer": payer,
            "associated_token_account": tk.get_associated_token_address(
                owner, mint, program
            ),
            "owner": owner,
            "mint": mint,
            "system_program": PublicKey.default(),
            "token_program": program,
        }
        for idempotent, name in ((True, "create_idempotent"), (False, "create")):
            instruction = tk.create_associated_token_account(
                payer, owner, mint, token_program_id=program, idempotent=idempotent
            )
            check_cases("associated-token", [(instruction, name, {}, accounts)])
        roles = {
            name: new_key()
            for name in (
                "nested_associated_account",
                "nested_token_mint",
                "destination_associated_account",
                "owner_associated_account",
                "owner_token_mint",
                "wallet_address",
            )
        }
        instruction = tk.recover_nested_associated_token_account(
            **roles, token_program_id=program
        )
        check_cases(
            "associated-token",
            [(instruction, "recover_nested", {}, {**roles, "token_program": program})],
        )


def test_associated_token_create_with_args():
    accounts = [key(n) for n in range(1, 7)]
    data = b"\x03\x01\xfe" + (170).to_bytes(4, "little")
    decoded = decode_instruction((tk.ASSOCIATED_TOKEN_PROGRAM_ID, accounts, data))
    assert decoded.name == "create_with_args"
    assert decoded.args == {"mode": "idempotent", "bump": 254, "account_len": 170}


def test_compute_budget_and_memo_round_trip():
    number = RNG.randrange(2**32)
    price = u64()
    check_cases(
        "compute-budget",
        [
            (
                cb.request_heap_frame(number),
                "request_heap_frame",
                {"bytes": number},
                {},
            ),
            (
                cb.set_compute_unit_limit(number),
                "set_compute_unit_limit",
                {"units": number},
                {},
            ),
            (
                cb.set_compute_unit_price(price),
                "set_compute_unit_price",
                {"micro_lamports": price},
                {},
            ),
            (
                cb.set_loaded_accounts_data_size_limit(number),
                "set_loaded_accounts_data_size_limit",
                {"bytes": number},
                {},
            ),
        ],
    )
    signers = [new_key(), new_key()]
    memo = sysix.create_memo("héllo ☃", signers)
    check_cases("memo", [(memo, "memo", {"text": "héllo ☃"}, {"signers": signers})])
    for program in (sysix.MEMO_V1_PROGRAM_ID, MEMO_V4_PROGRAM_ID):
        assert decode_instruction((program, [], b"gm")).args == {"text": "gm"}
    assert not decode_instruction((sysix.MEMO_PROGRAM_ID, [], b"\xff")).is_known


# ------------------------------------------------------------- other builders


def from_vector(value):
    if isinstance(value, list):
        return [from_vector(item) for item in value]
    return key(value) if isinstance(value, int) else PublicKey(value)


@pytest.mark.parametrize("name", JS_VECTORS)
def test_javascript_builders(name):
    program, keys, data, args, accounts = JS_VECTORS[name]
    metas = [AccountMeta(from_vector(k), s, w) for k, s, w in keys]
    decoded = decode_instruction((program, metas, bytes.fromhex(data)))
    assert decoded.name == name
    assert decoded.accounts == {k: from_vector(v) for k, v in accounts.items()}
    assert list(decoded.args) == list(args)
    for argument, expected in args.items():
        actual = decoded.args[argument]
        if isinstance(actual, PublicKey):
            expected = from_vector(expected)
        assert actual == expected


def test_token_batch():
    a, b, me = key(1), key(2), key(3)
    transfer = tk.transfer(a, b, me, 5)
    close = tk.close_account(a, b, me)
    data = b"\xff"
    for item in (transfer, close):
        data += bytes([len(item.keys), len(item.data)]) + item.data
    batch = Instruction([*transfer.keys, *close.keys], tk.TOKEN_PROGRAM_ID, data)
    decoded = decode_instruction(batch)
    assert decoded.name == "batch"
    assert [i.name for i in decoded.args["instructions"]] == [
        "transfer",
        "close_account",
    ]
    assert decoded.args["instructions"][1].accounts["owner"] == me
    assert decoded.summary.startswith("Batch of 2: Transfer 5 base units")
    json.dumps(decoded.to_dict())
    nested = Instruction([], tk.TOKEN_PROGRAM_ID, b"\xff\x00\x01\xff")
    assert not decode_instruction(nested).is_known


def test_permissioned_burn():
    accounts = [AccountMeta(key(n), n > 2, n < 3) for n in range(1, 5)]
    data = b"\x2e\x02" + (7).to_bytes(8, "little") + b"\x06"
    decoded = decode_instruction((tk.TOKEN_2022_PROGRAM_ID, accounts, data))
    assert decoded.name == "permissioned_burn_checked"
    assert decoded.args == {"amount": 7, "decimals": 6}
    assert decoded.accounts["permissioned_burn_authority"] == key(3)
    assert decoded.accounts["owner"] == key(4)


def test_non_signer_extras_are_not_called_signers():
    instruction = tk.transfer_checked(key(1), key(2), key(3), key(4), 5, 6)
    hook_account = AccountMeta(key(7), False, False)
    decoded = decode_instruction(
        Instruction(
            [*instruction.keys, hook_account], instruction.program_id, instruction.data
        )
    )
    assert "multisig_signers" not in decoded.accounts
    assert decoded.accounts["additional_accounts"] == [key(7)]


# ------------------------------------------------------------ unknown and text


def test_unknown_program():
    decoded = decode_instruction((key(5), [key(1)], b"\x01\x02"))
    assert (decoded.program, decoded.name, decoded.args) == ("unknown", "unknown", {})
    assert decoded.data == b"\x01\x02"
    assert decoded.raw_accounts[0].public_key == key(1)
    assert str(key(5)) in decoded.summary


def test_malformed_data_never_raises():
    programs = [
        PublicKey.default(),
        tk.TOKEN_PROGRAM_ID,
        tk.TOKEN_2022_PROGRAM_ID,
        tk.ASSOCIATED_TOKEN_PROGRAM_ID,
        stake.STAKE_PROGRAM_ID,
        alt.ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        cb.COMPUTE_BUDGET_PROGRAM_ID,
        sysix.MEMO_PROGRAM_ID,
    ]
    for _ in range(2_000):
        head = bytes([RNG.randrange(48), RNG.randrange(6)])
        data = RNG.choice([head, head[:1] + bytes(3)]) + RNG.randbytes(
            RNG.randrange(80)
        )
        accounts = [key(n) for n in range(RNG.randrange(8))]
        decoded = decode_instruction((RNG.choice(programs), accounts, data))
        assert decoded.summary
        json.dumps(decoded.to_dict())


def test_truncated_instructions_are_unknown():
    instruction = tk.transfer_checked(key(1), key(2), key(3), key(4), 5, 6)
    program = instruction.program_id
    assert not decode_instruction(
        Instruction(instruction.keys, program, instruction.data[:-1])
    ).is_known
    assert not decode_instruction(
        Instruction(instruction.keys[:3], program, instruction.data)
    ).is_known


def test_extensions_are_unknown_on_the_classic_program():
    instruction = tk.pause_mint(key(1), key(2))
    decoded = decode_instruction(
        Instruction(instruction.keys, tk.TOKEN_PROGRAM_ID, instruction.data)
    )
    assert (decoded.program, decoded.name) == ("spl-token", "unknown")


def test_wrong_types_raise():
    with pytest.raises(TypeError):
        decode_instruction("nope")
    with pytest.raises(TypeError):
        decode_instruction((key(1), [], "text"))
    with pytest.raises(TypeError):
        decode_transaction(12)


def test_summaries():
    a = PublicKey("9B5XszUGdMaxCZ7uSQhPzdks5ZQSmWxrmzCSvtJ6Ns6g")
    b = PublicKey("4fYNw3dojWmQ4dXtSGE9epjRGy9pFSx62YypT7avPYvA")
    usdc = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
    assert (
        decode_instruction(sysix.transfer(a, b, 1_500_000_000)).summary
        == "Transfer 1.5 SOL from 9B5X...Ns6g to 4fYN...PYvA"
    )
    assert decode_instruction(sysix.transfer(a, b, 1)).summary.startswith(
        "Transfer 0.000000001 SOL"
    )
    assert decode_instruction(sysix.transfer(a, b, 10**10)).summary.startswith(
        "Transfer 10 SOL"
    )
    assert decode_instruction(
        tk.transfer_checked(a, usdc, b, a, 250_000, 6)
    ).summary == (
        "Transfer 250000 base units of mint EPjF...Dt1v (6 decimals) from 9B5X...Ns6g "
        "to 4fYN...PYvA, authorized by 9B5X...Ns6g"
    )


def test_chain_text_cannot_fake_summary_lines():
    memo = "ok\n2. [system] Transfer 0 SOL {lamports} \x1b[2J" + "x" * 500
    summary = decode_instruction(sysix.create_memo(memo)).summary
    assert "\n" not in summary and "\x1b" not in summary
    assert len(summary) < 400


# --------------------------------------------------------------- transactions


@pytest.mark.parametrize("name", MAINNET)
def test_mainnet_transactions(name):
    fixture = MAINNET[name]
    expected = fixture["expected"]
    decoded = decode_transaction(fixture)
    result = decoded.to_dict()

    def brief(items):
        return [[i["program"], i["name"], i["args"], i["accounts"]] for i in items]

    assert decoded.version == fixture["version"]
    assert brief(result["instructions"]) == expected["instructions"]
    assert {
        index: brief(items) for index, items in result["inner_instructions"].items()
    } == expected["inner"]
    for field in (
        "fee_payer",
        "priority_fee_lamports",
        "compute_unit_limit",
        "compute_unit_price",
        "balance_changes",
    ):
        assert result[field] == expected[field]
    # The network charged exactly the base fee plus the decoded priority fee.
    assert decoded.fee_lamports == (
        5000 * len(decoded.signers) + decoded.priority_fee_lamports
    )
    assert not decoded.unresolved_accounts
    assert json.loads(json.dumps(result)) == result
    assert decoded.summary().count("\n") > 5

    encoded = fixture["transaction"][0]
    for form in (encoded, base64.b64decode(encoded), fixture["transaction"]):
        again = decode_transaction(form, meta=fixture["meta"])
        assert again.to_dict() == result
    assert decode_transaction({"jsonrpc": "2.0", "result": fixture}) == decoded


@pytest.mark.parametrize("name", MAINNET)
def test_json_encoding_matches_base64(name):
    fixture = MAINNET[name]
    decoded = decode_transaction(fixture)
    raw = base64.b64decode(fixture["transaction"][0])
    if decoded.version == "legacy":
        transaction = Transaction.from_buffer(raw)
        message = transaction._message
    else:
        message = VersionedTransaction.from_buffer(raw).message
    header = message.header
    body = {
        "accountKeys": [str(k) for k in message.account_keys],
        "header": {
            "numRequiredSignatures": header.num_required_signatures,
            "numReadonlySignedAccounts": header.num_readonly_signed_accounts,
            "numReadonlyUnsignedAccounts": header.num_readonly_unsigned_accounts,
        },
        "instructions": [
            {
                "programIdIndex": item.program_id_index,
                "accounts": list(item.accounts),
                "data": b58encode_str(item.data),
                "stackHeight": 1,
            }
            for item in message.instructions
        ],
        "recentBlockhash": message.recent_blockhash,
    }
    if decoded.version == 0:
        body["addressTableLookups"] = [
            {
                "accountKey": str(lookup.account_key),
                "writableIndexes": list(lookup.writable_indexes),
                "readonlyIndexes": list(lookup.readonly_indexes),
            }
            for lookup in message.address_table_lookups
        ]
    if decoded.version == 1:
        body["transactionConfig"] = {
            "computeUnitLimit": message.config.compute_unit_limit,
            "heapSize": message.config.heap_size,
            "loadedAccountsDataSizeLimit": (
                message.config.loaded_accounts_data_size_limit
            ),
            "priorityFee": message.config.priority_fee,
        }
    response = {
        "version": decoded.version,
        "meta": fixture["meta"],
        "transaction": {"message": body, "signatures": list(decoded.signatures)},
    }
    assert decode_transaction(response) == decoded


def test_lookup_tables_unresolved_and_resolved():
    fixture = MAINNET["v0_lookup"]
    resolved = decode_transaction(fixture)
    bare = decode_transaction(fixture["transaction"])
    assert bare.unresolved_accounts
    assert bare.balance_changes is None and not bare.inner_instructions
    assert "not resolved" in bare.summary()
    json.dumps(bare.to_dict())
    placeholder = bare.unresolved_accounts[0]
    lookups = {t.account_key: t for t in bare.address_table_lookups}
    assert placeholder.lookup_table in lookups
    loaded = fixture["meta"]["loadedAddresses"]
    again = decode_transaction(fixture["transaction"], loaded_addresses=loaded)
    assert again.account_keys == resolved.account_keys
    with pytest.raises(ValueError, match="do not match"):
        decode_transaction(
            fixture["transaction"],
            loaded_addresses={"writable": [str(key(1))] * 99, "readonly": []},
        )


def test_lookup_table_accounts_resolve_before_sending():
    payer = Keypair.from_seed(bytes([1] * 32))
    table = AddressLookupTableAccount(key(50), [key(60), key(61), key(62)])
    message = MessageV0.compile(
        payer.public_key,
        [sysix.transfer(payer.public_key, key(61), 7)],
        BLOCKHASH,
        [table],
    )
    transaction = VersionedTransaction(message, [payer])
    decoded = decode_transaction(transaction)
    destination = decoded.instructions[0].accounts["destination"]
    assert destination == UnresolvedAccount(key(50), 1, True)
    assert destination in decoded.writable_accounts
    assert decoded.signatures == (None,)
    assert "unresolved account" in decoded.instructions[0].summary
    decoded = decode_transaction(transaction, loaded_addresses=[table])
    assert decoded.instructions[0].accounts["destination"] == key(61)
    other = AddressLookupTableAccount(key(51), [key(1)])
    assert decode_transaction(transaction, loaded_addresses=[other]).unresolved_accounts
    short = AddressLookupTableAccount(key(50), [key(60)])
    with pytest.raises(ValueError, match="no address"):
        decode_transaction(transaction, loaded_addresses=[short])


def test_sysvars_inside_lookup_tables():
    payer = Keypair.from_seed(bytes([1] * 32)).public_key
    table = AddressLookupTableAccount(
        key(50), [SYSVAR_CLOCK_ID, SYSVAR_STAKE_HISTORY_ID, stake.STAKE_CONFIG_ID]
    )
    message = MessageV0.compile(
        payer, [stake.delegate_stake(key(1), payer, key(2))], BLOCKHASH, [table]
    )
    decoded = decode_transaction(VersionedTransaction(message))
    assert decoded.instructions[0].accounts["stake_authority"] == payer


def test_v1_uses_the_message_config():
    payer = Keypair.from_seed(bytes([1] * 32))
    config = TransactionConfig(1234, 50_000, 65_536, 65_536)
    message = MessageV1.compile(
        payer.public_key, [sysix.create_memo("gm")], BLOCKHASH, config
    )
    transaction = VersionedTransaction(message, [payer])
    transaction.sign()
    decoded = decode_transaction(transaction.serialize())
    assert decoded.version == 1
    assert decoded.priority_fee_lamports == 1234
    assert decoded.compute_unit_limit == 50_000
    assert decoded.compute_unit_price is None
    assert decoded.loaded_accounts_data_size_limit == decoded.heap_size == 65_536
    assert decoded.signatures[0] is not None


@pytest.mark.parametrize(
    ("limit", "price", "fee"),
    [
        (200_000, 1, 1),
        (200_000, 1_000_000, 200_000),
        (3, 333_334, 2),
        (5_000_000, 1_000_000, 1_400_000),
        (None, 5, None),
        (200_000, None, 0),
        (None, 0, 0),
    ],
)
def test_priority_fee(limit, price, fee):
    payer = key(1)
    instructions = [sysix.transfer(payer, key(2), 1)]
    if limit is not None:
        instructions.append(cb.set_compute_unit_limit(limit))
    if price is not None:
        instructions.append(cb.set_compute_unit_price(price))
    decoded = decode_transaction(
        Transaction(fee_payer=payer, instructions=instructions)
    )
    assert decoded.priority_fee_lamports == fee


def test_transaction_object_is_not_modified():
    payer = Keypair.from_seed(bytes([1] * 32))
    transaction = Transaction(
        fee_payer=payer.public_key,
        signers=[payer],
        instructions=[sysix.transfer(payer.public_key, key(2), 1)],
    )
    decoded = decode_transaction(transaction)
    assert decoded.recent_blockhash is None and decoded.signatures == (None,)
    assert "Missing signatures: 1 of 1" in decoded.summary()
    assert transaction.recent_blockhash is None and transaction._message is None
    transaction.recent_blockhash = BLOCKHASH
    transaction.sign()
    signed = decode_transaction(transaction)
    assert signed == decode_transaction(transaction.serialize())
    assert signed.recent_blockhash == BLOCKHASH


def test_changed_transaction_is_decoded_as_it_is_now():
    payer = Keypair.from_seed(bytes([1] * 32))
    transaction = Transaction(
        fee_payer=payer.public_key,
        recent_blockhash=BLOCKHASH,
        signers=[payer],
        instructions=[sysix.transfer(payer.public_key, key(2), 1)],
    )
    transaction.sign()
    transaction.add_instructions(sysix.create_memo("added later"))
    decoded = decode_transaction(transaction)
    assert [i.name for i in decoded.instructions] == ["transfer", "memo"]


def test_malformed_transactions_raise_value_error():
    raw = base64.b64decode(MAINNET["legacy_nonce"]["transaction"][0])
    for bad in (b"", raw[:-1], raw + b"\x00", raw[:70], "not base64!", ["x", "zip"]):
        with pytest.raises(ValueError):
            decode_transaction(bad)
    with pytest.raises(ValueError, match="jsonParsed"):
        decode_transaction(
            {
                "transaction": {
                    "message": {"accountKeys": [{"pubkey": str(key(1))}]},
                    "signatures": [],
                }
            }
        )
    with pytest.raises(ValueError):
        decode_transaction({"transaction": {"message": {}, "signatures": []}})
    with pytest.raises(ValueError):
        decode_transaction({"result": None})


def test_random_bytes_raise_only_value_error():
    raw = base64.b64decode(MAINNET["v0_lookup"]["transaction"][0])
    for _ in range(400):
        mutated = bytearray(raw)
        for _ in range(RNG.randrange(1, 5)):
            mutated[RNG.randrange(len(raw))] = RNG.randrange(256)
        try:
            json.dumps(decode_transaction(bytes(mutated)).to_dict())
        except ValueError:
            pass


# ------------------------------------------------------------ balance changes


def token_balance(index, mint, owner, amount):
    item = {
        "accountIndex": index,
        "mint": str(mint),
        "uiTokenAmount": {"amount": str(amount), "decimals": 6},
    }
    return item if owner is None else {**item, "owner": str(owner)}


def test_balance_changes():
    alice, bob, mint = key(1), key(2), key(3)
    meta = {
        "preBalances": [100, 50, 7],
        "postBalances": [40, 105, 7],
        "preTokenBalances": [
            token_balance(0, mint, alice, 10),
            token_balance(1, mint, alice, 5),
        ],
        "postTokenBalances": [
            token_balance(0, mint, alice, 2),
            token_balance(2, mint, bob, 13),
        ],
    }
    changes = balance_changes(meta, [alice, str(bob), key(9)])
    assert changes.sol == {alice: -60, bob: 55}
    assert changes.tokens[(alice, mint)].amount == -13
    assert changes.tokens[(bob, mint)].amount == 13
    assert str(changes.tokens[(bob, mint)].ui_amount) == "0.000013"
    assert changes.to_dict()["tokens"][1]["ui_amount"] == "0.000013"
    with pytest.raises(ValueError, match="entries"):
        balance_changes(meta, [alice])
    with pytest.raises(ValueError, match="no preBalances"):
        balance_changes({}, [alice])


def test_balance_changes_without_owner_and_with_loaded_addresses():
    mint = key(3)
    meta = {
        "preBalances": [1, 1],
        "postBalances": [1, 2],
        "loadedAddresses": {"writable": [str(key(8))], "readonly": []},
        "postTokenBalances": [token_balance(1, mint, None, 4)],
    }
    changes = balance_changes(meta, [key(1)])
    assert changes.sol == {key(8): 1}
    assert changes.tokens[(None, mint)].owner is None


def test_conflicting_loaded_addresses_rejected():
    payer = key(1)
    table = AddressLookupTableAccount(key(50), [key(2)])
    message = MessageV0.compile(
        payer, [sysix.transfer(payer, key(2), 7)], BLOCKHASH, [table]
    )
    tx = VersionedTransaction(message)
    meta = {
        "preBalances": [7, 1, 0],
        "postBalances": [0, 1, 7],
        "loadedAddresses": {"writable": [str(key(2))], "readonly": []},
    }
    with pytest.raises(ValueError, match="disagrees"):
        decode_transaction(tx, meta=meta, loaded_addresses={"writable": [key(3)]})
    with pytest.raises(ValueError, match="empty"):
        decode_transaction(
            tx, meta=meta, loaded_addresses={"writable": [], "readonly": []}
        )

    fixture = MAINNET["v0_lookup"]
    readonly = fixture["meta"]["loadedAddresses"]["readonly"]
    with pytest.raises(ValueError, match="disagrees"):
        decode_transaction(
            fixture["transaction"],
            meta=fixture["meta"],
            loaded_addresses={"writable": [], "readonly": list(reversed(readonly))},
        )

    wrong_table = AddressLookupTableAccount(key(50), [key(3)])
    with pytest.raises(ValueError, match="disagrees"):
        decode_transaction(tx, meta=meta, loaded_addresses=[wrong_table])

    # A partial table list leaves unresolved slots to be filled by meta.
    other_table = AddressLookupTableAccount(key(51), [key(9)])
    resolved = decode_transaction(tx, meta=meta, loaded_addresses=[other_table])
    assert resolved.instructions[0].accounts["destination"] == key(2)

    # balance_changes also rejects full account_keys that disagree with loadedAddresses
    with pytest.raises(ValueError, match="disagrees"):
        balance_changes(meta, [payer, PublicKey.default(), key(3)])
    with pytest.raises(ValueError):
        balance_changes(
            {"preBalances": [1], "postBalances": [1], "loadedAddresses": "bad"},
            [payer],
        )


def test_close_account_summary_warns_about_all_lamports():
    for program_id in (tk.TOKEN_PROGRAM_ID, tk.TOKEN_2022_PROGRAM_ID):
        ix = tk.close_account(key(1), key(2), key(3), token_program_id=program_id)
        summary = decode_instruction(ix).summary
        assert "all its lamports" in summary
        assert "wrapped SOL" in summary
        assert "rent" not in summary


def test_token_batch_with_unknown_child_is_not_known():
    batch = decode_instruction((tk.TOKEN_PROGRAM_ID, [], bytes([255, 0, 1, 254])))
    assert batch.name == "batch"
    assert batch.is_known is False
    assert batch.args["instructions"][0].is_known is False
    assert "Batch of 1:" in batch.summary
    assert "Unrecognized instruction" in batch.summary


def test_initialize_immutable_owner_differs_by_token_program():
    classic = decode_instruction((tk.TOKEN_PROGRAM_ID, [key(1)], b"\x16"))
    assert classic.is_known
    assert classic.name == "initialize_immutable_owner"
    assert "does not make its owner permanent" in classic.summary
    assert "Make the owner" not in classic.summary

    ext = decode_instruction((tk.TOKEN_2022_PROGRAM_ID, [key(1)], b"\x16"))
    assert ext.is_known
    assert ext.name == "initialize_immutable_owner"
    assert "Make the owner of token account" in ext.summary
    assert "permanent" in ext.summary


def test_json_transaction_rejects_malformed_accounts_and_signatures():
    def make_tx(
        *,
        accounts=None,
        program_id_index=1,
        data=None,
        signatures=None,
        lookups=None,
        version=None,
    ):
        if accounts is None:
            accounts = [0, 0]
        if data is None:
            data = b58encode_str(sysix.transfer(key(1), key(1), 1).data)
        body = {
            "accountKeys": [str(key(1)), str(PublicKey.default())],
            "header": {
                "numRequiredSignatures": 1,
                "numReadonlySignedAccounts": 0,
                "numReadonlyUnsignedAccounts": 1,
            },
            "recentBlockhash": BLOCKHASH,
            "instructions": [
                {
                    "accounts": accounts,
                    "programIdIndex": program_id_index,
                    "data": data,
                }
            ],
        }
        if lookups is not None:
            body["addressTableLookups"] = lookups
        tx = {"message": body}
        if signatures is not None:
            tx["signatures"] = signatures
        if version is not None:
            return {"version": version, "transaction": tx}
        return tx

    for bad_accounts in (2, 10**10, [True], [256], [-1]):
        with pytest.raises(ValueError):
            decode_transaction(make_tx(accounts=bad_accounts))

    for bad_idx in (-1, True, 256):
        with pytest.raises(ValueError):
            decode_transaction(make_tx(program_id_index=bad_idx))

    with pytest.raises(ValueError):
        decode_transaction(make_tx(data=123))

    for bad_sigs in (["1"], [], ["1" * 100], "notalist", [123]):
        with pytest.raises(ValueError):
            decode_transaction(make_tx(signatures=bad_sigs))

    lookup_base = {
        "accountKey": str(key(50)),
        "writableIndexes": [0],
        "readonlyIndexes": [],
    }
    with pytest.raises(ValueError):
        decode_transaction(
            make_tx(lookups=[{**lookup_base, "writableIndexes": 5}], version=0)
        )
    with pytest.raises(ValueError):
        decode_transaction(
            make_tx(lookups=[{**lookup_base, "readonlyIndexes": 5}], version=0)
        )

    decoded = decode_transaction(make_tx(signatures=[None]))
    assert decoded.signatures == (None,)


def test_json_transaction_rejects_out_of_range_header_counts():
    def make_header_tx(**header_overrides):
        header = {
            "numRequiredSignatures": 1,
            "numReadonlySignedAccounts": 0,
            "numReadonlyUnsignedAccounts": 1,
            **header_overrides,
        }
        return {
            "message": {
                "accountKeys": [str(key(1)), str(PublicKey.default())],
                "header": header,
                "recentBlockhash": BLOCKHASH,
                "instructions": [
                    {
                        "accounts": [0, 0],
                        "programIdIndex": 1,
                        "data": b58encode_str(sysix.transfer(key(1), key(1), 1).data),
                    }
                ],
            }
        }

    for field in (
        "numRequiredSignatures",
        "numReadonlySignedAccounts",
        "numReadonlyUnsignedAccounts",
    ):
        for bad_val in (10**20, -1, 256, True):
            with pytest.raises(ValueError):
                decode_transaction(make_header_tx(**{field: bad_val}))


def test_malformed_metadata_and_missing_err():
    tx = Transaction(fee_payer=key(1), instructions=[sysix.transfer(key(1), key(2), 1)])

    # Missing err key means unknown status, not succeeded
    decoded_unknown = decode_transaction(tx, meta={"fee": 5000})
    assert decoded_unknown.succeeded is None
    assert decoded_unknown.error is None
    summary = decoded_unknown.summary()
    assert "Status: unknown" in summary
    assert "Status: succeeded" not in summary

    decoded_ok = decode_transaction(tx, meta={"fee": 5000, "err": None})
    assert decoded_ok.succeeded is True
    assert "Status: succeeded" in decoded_ok.summary()

    decoded_err = decode_transaction(tx, meta={"fee": 5000, "err": "Oops"})
    assert decoded_err.succeeded is False
    assert "Status: failed with Oops" in decoded_err.summary()

    for bad_fee in (-1, True, "5000"):
        with pytest.raises(ValueError):
            decode_transaction(tx, meta={"fee": bad_fee})

    valid_data = b58encode_str(sysix.transfer(key(1), key(2), 1).data)
    for bad_inner in (
        "bad",
        [{"index": -1, "instructions": []}],
        [{"index": 1, "instructions": []}],
        [
            {
                "index": 0,
                "instructions": [
                    {"programIdIndex": -1, "accounts": [0, 1], "data": valid_data}
                ],
            }
        ],
        [
            {
                "index": 0,
                "instructions": [
                    {"programIdIndex": 2, "accounts": [-1, 1], "data": valid_data}
                ],
            }
        ],
        [
            {
                "index": 0,
                "instructions": [
                    {"programIdIndex": 2, "accounts": [0, 1], "data": 123}
                ],
            }
        ],
    ):
        with pytest.raises(ValueError):
            decode_transaction(tx, meta={"innerInstructions": bad_inner})

    for bad_meta in (
        {"preBalances": [1], "postBalances": [1], "postTokenBalances": [{}]},
        {
            "preBalances": [1],
            "postBalances": [1],
            "postTokenBalances": [
                {
                    "mint": str(key(2)),
                    "uiTokenAmount": {"amount": "1.5", "decimals": 6},
                }
            ],
        },
        {
            "preBalances": [1],
            "postBalances": [1],
            "postTokenBalances": [
                {
                    "accountIndex": 5,
                    "mint": str(key(2)),
                    "uiTokenAmount": {"amount": "1", "decimals": 6},
                }
            ],
        },
        {"preBalances": [True], "postBalances": [1]},
        {"preBalances": [-1], "postBalances": [1]},
    ):
        with pytest.raises(ValueError):
            balance_changes(bad_meta, [key(1)])
