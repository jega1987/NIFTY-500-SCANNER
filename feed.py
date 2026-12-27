"""Live Nifty and Bank Nifty ticks from Dhan's market feed. For display only: no signal uses them."""
import json
import logging
import struct
import time

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

log = logging.getLogger("feed")
URL = "wss://api-feed.dhan.co?version=2&token={}&clientId={}&authType=2"
REFUSED = {805: "too many live feeds are open on this Dhan account", 806: "the Data API plan is not active",
           807: "the token has expired", 808: "the client ID is not valid", 809: "the login was refused"}


def parse(packet):
    """("tick", security id, price), ("closed", why, None), or None for packets not used here."""
    if not isinstance(packet, bytes) or len(packet) < 8:
        return None
    if packet[0] == 2 and len(packet) >= 12:
        _code, _size, _segment, sid, price = struct.unpack("<BHBIf", packet[:12])
        return "tick", str(sid), round(price, 2)
    if packet[0] == 50 and len(packet) >= 10:
        code = struct.unpack("<H", packet[8:10])[0]
        return "closed", REFUSED.get(code, f"code {code}"), None
    return None


class Feed:
    def __init__(self, worker, open_socket=connect, sleep=time.sleep):
        self.worker, self.open_socket, self.sleep = worker, open_socket, sleep
        self.seen = False       # one tick after a start proves the feed, also when the market is closed

    def run(self):
        """Keeps the feed open in market hours. A failure here never touches the scanner."""
        wait, said = 5, None
        while True:
            sids = self.worker.index_ids()
            if not (sids and self.worker.dhan.token) or (self.seen and not self.worker.market_hours()):
                self.sleep(5)
                continue
            try:
                self.listen(sids)
                wait, said = 5, None
            except Exception as exc:
                # Never log the exception text as it is: the address holds the token.
                why = (f"HTTP {exc.response.status_code}" if isinstance(exc, InvalidStatus)
                       else str(exc) if isinstance(exc, FeedClosed) else type(exc).__name__)
                if why != said:
                    log.warning("Index feed closed: %s. Prices come from the slower poll until it is back", why)
                    said = why
                self.sleep(wait)
                wait = min(wait * 2, 30 if self.worker.market_hours() else 3600)

    def listen(self, sids):
        dhan = self.worker.dhan
        with self.open_socket(URL.format(dhan.token, dhan.client_id), open_timeout=15, close_timeout=3) as ws:
            ws.send(json.dumps({"RequestCode": 15, "InstrumentCount": len(sids), "InstrumentList": [
                {"ExchangeSegment": "IDX_I", "SecurityId": s} for s in sids]}))
            while self.worker.market_hours() or not self.seen:
                got = parse(ws.recv(timeout=60))
                if got and got[0] == "closed":
                    raise FeedClosed(got[1])
                if got:
                    if not self.seen:
                        log.info("Index feed is live")
                    self.seen = True
                    self.worker.tick(got[1], got[2])


class FeedClosed(Exception):
    pass
