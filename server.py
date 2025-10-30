import asyncio
from typing import Any, Dict, List, Optional, Tuple

from mcp.server.fastmcp import FastMCP

from vnpy_ctp import CtpGateway
from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.object import (
    SubscribeRequest,
    OrderRequest,
    CancelRequest,
    OrderData,
    AccountData,
    PositionData,
    TickData,
    Direction,
    OrderType,
    Offset,
    Exchange,
)


mcp = FastMCP("ctp_mcp")


class VnpyContext:
    """Holds vn.py engine/gateway state and provides thread-safe operations."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.event_engine: Optional[EventEngine] = None
        self.main_engine: Optional[MainEngine] = None
        self.gateway_name: str = "ctp_gateway"
        self._loop = asyncio.get_event_loop()

    async def ensure_initialized(self) -> None:
        if self.event_engine and self.main_engine:
            return
        async with self._lock:
            if self.event_engine and self.main_engine:
                return
            # Initialize engines
            self.event_engine = EventEngine()
            self.main_engine = MainEngine(self.event_engine)
            self.main_engine.add_gateway(CtpGateway, self.gateway_name)

    async def _to_thread(self, func, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)

    async def connect(self, setting: Dict[str, Any]) -> str:
        await self.ensure_initialized()
        assert self.main_engine is not None
        gateway = self.main_engine.gateways[self.gateway_name]
        # Connect is blocking, run in thread
        await self._to_thread(gateway.connect, setting)
        return "connected"

    async def close(self) -> str:
        if not self.main_engine:
            return "already_closed"
        await self._to_thread(self.main_engine.close)
        self.main_engine = None
        self.event_engine = None
        return "closed"

    async def query_account(self) -> List[Dict[str, Any]]:
        await self.ensure_initialized()
        assert self.main_engine is not None
        await self._to_thread(self.main_engine.gateways[self.gateway_name].query_account)
        accounts: List[AccountData] = await self._to_thread(self.main_engine.get_all_accounts)
        return [serialize_dataclass(a) for a in accounts]

    async def query_position(self) -> List[Dict[str, Any]]:
        await self.ensure_initialized()
        assert self.main_engine is not None
        await self._to_thread(self.main_engine.gateways[self.gateway_name].query_position)
        positions: List[PositionData] = await self._to_thread(self.main_engine.get_all_positions)
        return [serialize_dataclass(p) for p in positions]

    async def subscribe(self, symbol: str, exchange: str) -> str:
        await self.ensure_initialized()
        assert self.main_engine is not None
        exchange_enum = parse_exchange(exchange)
        req = SubscribeRequest(symbol=symbol, exchange=exchange_enum)
        await self._to_thread(self.main_engine.subscribe, req, self.gateway_name)
        return "subscribed"

    async def get_tick(self, vt_symbol: Optional[str] = None, symbol: Optional[str] = None, exchange: Optional[str] = None) -> Optional[Dict[str, Any]]:
        await self.ensure_initialized()
        assert self.main_engine is not None
        if not vt_symbol:
            if not (symbol and exchange):
                raise ValueError("Provide either vt_symbol or both symbol and exchange")
            vt_symbol = f"{symbol}.{parse_exchange(exchange).value}"
        tick: Optional[TickData] = await self._to_thread(self.main_engine.get_tick, vt_symbol)
        return serialize_dataclass(tick) if tick else None

    async def send_order(
        self,
        symbol: str,
        exchange: str,
        direction: str,
        order_type: str,
        volume: float,
        price: float,
        offset: str = "OPEN",
        reference: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self.ensure_initialized()
        assert self.main_engine is not None
        req = OrderRequest(
            symbol=symbol,
            exchange=parse_exchange(exchange),
            direction=parse_direction(direction),
            type=parse_order_type(order_type),
            volume=volume,
            price=price,
            offset=parse_offset(offset),
            reference=reference or "",
        )
        vt_orderid = await self._to_thread(self.main_engine.send_order, req, self.gateway_name)
        # Some versions return vt_orderid string, others OrderData list; handle both
        if isinstance(vt_orderid, str):
            return {"vt_orderid": vt_orderid}
        if isinstance(vt_orderid, list) and vt_orderid and isinstance(vt_orderid[0], OrderData):
            return serialize_dataclass(vt_orderid[0])
        return {"result": vt_orderid}

    async def get_orders(self) -> List[Dict[str, Any]]:
        await self.ensure_initialized()
        assert self.main_engine is not None
        orders: List[OrderData] = await self._to_thread(self.main_engine.get_all_orders)
        return [serialize_dataclass(o) for o in orders]

    async def cancel_order(self, orderid: Optional[str], symbol: str, exchange: str) -> Any:
        await self.ensure_initialized()
        assert self.main_engine is not None
        if not orderid:
            # fallback to last order if not provided
            orders: List[OrderData] = await self._to_thread(self.main_engine.get_all_orders)
            if not orders:
                raise ValueError("No orders available to cancel")
            orderid = orders[-1].orderid
        req = CancelRequest(orderid=orderid, symbol=symbol, exchange=parse_exchange(exchange))
        return await self._to_thread(self.main_engine.cancel_order, req, self.gateway_name)


ctx = VnpyContext()


def parse_exchange(s: str) -> Exchange:
    s = s.strip().upper()
    # Accept raw values like "DCE" or their enum names
    try:
        return Exchange[s]
    except Exception:
        return Exchange(s)


def parse_direction(s: str) -> Direction:
    s = s.strip().upper()
    try:
        return Direction[s]
    except Exception:
        return Direction(s)


def parse_order_type(s: str) -> OrderType:
    s = s.strip().upper()
    try:
        return OrderType[s]
    except Exception:
        return OrderType(s)


def parse_offset(s: str) -> Offset:
    s = s.strip().upper()
    try:
        return Offset[s]
    except Exception:
        return Offset(s)


def serialize_dataclass(obj: Any) -> Any:
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, list):
        return [serialize_dataclass(i) for i in obj]
    if isinstance(obj, dict):
        return {k: serialize_dataclass(v) for k, v in obj.items()}
    d = {}
    for k, v in vars(obj).items():
        if hasattr(v, "value") and hasattr(v, "name"):
            # likely an Enum
            d[k] = getattr(v, "value", getattr(v, "name", str(v)))
        else:
            d[k] = v
    return d


# MCP Tools


@mcp.tool()
async def connect(setting: Dict[str, Any]) -> str:
    """Connect to CTP with given gateway setting. Returns status string."""
    return await ctx.connect(setting)


@mcp.tool()
async def close() -> str:
    """Close vn.py MainEngine and release resources."""
    return await ctx.close()


@mcp.tool()
async def query_account() -> List[Dict[str, Any]]:
    """Query and return account list."""
    return await ctx.query_account()


@mcp.tool()
async def query_position() -> List[Dict[str, Any]]:
    """Query and return positions list."""
    return await ctx.query_position()


@mcp.tool()
async def subscribe(symbol: str, exchange: str) -> str:
    """Subscribe to market data for symbol@exchange (e.g., c2601@DCE)."""
    return await ctx.subscribe(symbol, exchange)


@mcp.tool()
async def get_tick(vt_symbol: Optional[str] = None, symbol: Optional[str] = None, exchange: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Get latest tick by vt_symbol (like c2601.DCE) or symbol+exchange."""
    return await ctx.get_tick(vt_symbol, symbol, exchange)


@mcp.tool()
async def send_order(
    symbol: str,
    exchange: str,
    direction: str,
    order_type: str,
    volume: float,
    price: float,
    offset: str = "OPEN",
    reference: Optional[str] = None,
) -> Dict[str, Any]:
    """Send an order. Returns vt_orderid or created order data."""
    return await ctx.send_order(symbol, exchange, direction, order_type, volume, price, offset, reference)


@mcp.tool()
async def get_orders() -> List[Dict[str, Any]]:
    """Return all orders currently known to the engine."""
    return await ctx.get_orders()


@mcp.tool()
async def cancel_order(orderid: Optional[str], symbol: str, exchange: str) -> Any:
    """Cancel an order by orderid (if omitted, cancels the most recent one)."""
    return await ctx.cancel_order(orderid, symbol, exchange)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()


