window.PAPER_DEMO = {
  "account_id": "S001",
  "initial": "10000",
  "cash": "4985.6926",
  "spot_value": "5100",
  "perp_upnl": "19.8",
  "equity": "10105.4926",
  "net": "105.4926",
  "fees": "3.5054",
  "funding": "0.198",
  "signal": {
    "schema_version": "3",
    "account_id": "S001",
    "account_mode": "portfolio_margin",
    "strategy_id": "combined-hourly",
    "strategy_version": "code-v1",
    "rule_version": "course-pm-v1",
    "signal_id": "S001-21",
    "sequence": 21,
    "data_snapshot_id": "hour-10-r1",
    "universe_version": "combined-class-v1",
    "data_cutoff_at": "2026-12-06T02:00:00Z",
    "generated_at": "2026-12-06T02:05:00Z",
    "valid_from": "2026-12-06T02:05:00Z",
    "expires_at": "2026-12-06T03:05:00Z",
    "status": "target",
    "targets": [
      {
        "instrument_id": "BINANCE_ALPHA:ALPHA_175USDT:SPOT",
        "weight": "0.50"
      },
      {
        "instrument_id": "BINANCE_UM:BTCUSDT:PERP",
        "weight": "-0.20"
      }
    ]
  },
  "items": [
    {
      "label": "Alpha 现货",
      "symbol": "ALPHA_175USDT",
      "instrument": "BINANCE_ALPHA:ALPHA_175USDT:SPOT",
      "asset": "ALPHA_175",
      "weight": "0.50",
      "target": "500",
      "position": "500",
      "filled": "500",
      "cost": "10.022",
      "reference": "10",
      "price": "10.20",
      "notional": "5011",
      "fee": "2.5055",
      "unrealized": "89",
      "slippage": "22",
      "side": "买入",
      "priceLabel": "Alpha 小时收盘价",
      "key": "alpha",
      "levels": [
        [
          "卖一",
          "10.01",
          "200",
          "200",
          "成交"
        ],
        [
          "卖二",
          "10.02",
          "200",
          "200",
          "成交"
        ],
        [
          "卖三",
          "10.05",
          "500",
          "100",
          "成交"
        ]
      ],
      "book": {
        "id": "alpha-execution-7002",
        "raw": "{\n  \"schema\": \"execution-side-evidence-v1\",\n  \"instrument_id\": \"BINANCE_ALPHA:ALPHA_175USDT:SPOT\",\n  \"source_update_id\": \"7002\",\n  \"scope\": \"execution_side_prefix\",\n  \"side\": \"asks\",\n  \"best_bid\": \"9.99\",\n  \"best_ask\": \"10.01\",\n  \"levels\": [\n    {\n      \"price\": \"10.01\",\n      \"available_quantity\": \"200\",\n      \"planned_quantity\": \"200\"\n    },\n    {\n      \"price\": \"10.02\",\n      \"available_quantity\": \"200\",\n      \"planned_quantity\": \"200\"\n    },\n    {\n      \"price\": \"10.05\",\n      \"available_quantity\": \"500\",\n      \"planned_quantity\": \"100\"\n    }\n  ],\n  \"requested_quantity\": \"500\",\n  \"previous_account_consumption\": [],\n  \"signal_id\": \"S001-21\",\n  \"account_id\": \"S001\",\n  \"request_at\": \"2026-12-06T02:05:01.050Z\",\n  \"received_at\": \"2026-12-06T02:05:01.080Z\",\n  \"persisted_at\": \"2026-12-06T02:05:01.090Z\",\n  \"source_event_at\": \"2026-12-06T02:05:01.070Z\",\n  \"requested_limit\": 100,\n  \"observed_side_levels\": 3,\n  \"endpoint\": \"/bapi/defi/v1/public/alpha-trade/fullDepth\",\n  \"quality\": \"synthetic_example\",\n  \"source\": \"binance_alpha\"\n}\n",
        "sha256": "9ba2be22887e973d24601c4b3a99a3840cf06dc60e2e3b8b01237d9836b9a16e"
      },
      "result": "completed",
      "committed_at": "2026-12-06T02:05:01.100Z"
    },
    {
      "label": "USDT 永续",
      "symbol": "BTCUSDT",
      "instrument": "BINANCE_UM:BTCUSDT:PERP",
      "asset": "BTC",
      "weight": "-0.20",
      "target": "-0.020",
      "position": "-0.020",
      "filled": "0.020",
      "cost": "99990",
      "reference": "100000",
      "price": "99000",
      "notional": "1999.8",
      "fee": "0.9999",
      "unrealized": "19.8",
      "slippage": "1",
      "side": "卖出开空",
      "priceLabel": "永续标记价小时收盘",
      "key": "perp",
      "levels": [
        [
          "买一",
          "99990",
          "0.020",
          "0.020",
          "成交"
        ]
      ],
      "book": {
        "id": "perp-execution-7002",
        "raw": "{\n  \"schema\": \"execution-side-evidence-v1\",\n  \"instrument_id\": \"BINANCE_UM:BTCUSDT:PERP\",\n  \"source_update_id\": \"7002\",\n  \"scope\": \"execution_side_prefix\",\n  \"side\": \"bids\",\n  \"best_bid\": \"99990\",\n  \"best_ask\": \"100010\",\n  \"levels\": [\n    {\n      \"price\": \"99990\",\n      \"available_quantity\": \"0.020\",\n      \"planned_quantity\": \"0.020\"\n    }\n  ],\n  \"requested_quantity\": \"0.020\",\n  \"previous_account_consumption\": [],\n  \"signal_id\": \"S001-21\",\n  \"account_id\": \"S001\",\n  \"request_at\": \"2026-12-06T02:05:01.050Z\",\n  \"received_at\": \"2026-12-06T02:05:01.080Z\",\n  \"persisted_at\": \"2026-12-06T02:05:01.090Z\",\n  \"source_event_at\": \"2026-12-06T02:05:01.070Z\",\n  \"requested_limit\": 100,\n  \"observed_side_levels\": 2,\n  \"endpoint\": \"/fapi/v1/depth\",\n  \"quality\": \"synthetic_example\",\n  \"source\": \"binance_um\"\n}\n",
        "sha256": "5c33e8154d9c77ee74d7b7f91212429e2d981915d994b0a6a3a443720391b3c5"
      },
      "result": "completed",
      "committed_at": "2026-12-06T02:05:01.110Z"
    }
  ]
};
