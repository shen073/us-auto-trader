"""Read-only connectivity check: no orders are placed."""
import moomoo as mm

q = mm.OpenQuoteContext(host="127.0.0.1", port=11111)
t = mm.OpenSecTradeContext(filter_trdmarket=mm.TrdMarket.US, host="127.0.0.1", port=11111,
                           security_firm=mm.SecurityFirm.FUTUMY)
try:
    ret, d = q.get_global_state()
    print("global state:", ret, d if ret != mm.RET_OK else {k: d.get(k) for k in ("market_us", "qot_logined", "trd_logined", "server_ver")})
    ret, d = t.get_acc_list()
    print("accounts:", ret)
    print(d[["acc_id", "trd_env", "acc_type", "trdmarket_auth"]].to_string() if ret == mm.RET_OK else d)
    ret, d = t.accinfo_query(trd_env=mm.TrdEnv.SIMULATE, currency="USD")
    print("sim account:", ret)
    print(d[["total_assets", "cash", "market_val"]].to_string() if ret == mm.RET_OK else d)
    ret, d = t.position_list_query(trd_env=mm.TrdEnv.SIMULATE)
    print("sim positions:", ret, (d[["code", "qty"]].to_string() if ret == mm.RET_OK and len(d) else d if ret != mm.RET_OK else "none"))
    ret, d = q.get_market_snapshot(["US.AAPL"])
    print("AAPL snapshot:", ret, d[["code", "last_price", "update_time"]].to_string() if ret == mm.RET_OK else d)
finally:
    q.close()
    t.close()
