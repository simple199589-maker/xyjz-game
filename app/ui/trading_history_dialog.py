"""The trading panel's read-only purchase history dialog."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from app.core.trading_history import TradingPurchaseHistory, TradingResellHistory


def _history_table(page: ttk.Frame, columns: tuple) -> tuple[ttk.Treeview, tk.StringVar]:
    page.columnconfigure(0, weight=1)
    page.rowconfigure(1, weight=1)
    status = tk.StringVar(master=page)
    ttk.Label(page, textvariable=status, style="Muted.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
    tree = ttk.Treeview(page, columns=[column[0] for column in columns], show="headings", height=12)
    for key, title, width, anchor in columns:
        tree.heading(key, text=title)
        tree.column(key, width=width, anchor=anchor, stretch=(key == "name"))
    scrollbar = ttk.Scrollbar(page, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scrollbar.set)
    tree.grid(row=1, column=0, sticky="nsew")
    scrollbar.grid(row=1, column=1, sticky="ns")
    return tree, status


def show_purchase_history(parent: tk.Misc, history: TradingPurchaseHistory):
    window = tk.Toplevel(parent)
    window.withdraw()
    window.transient(parent)
    window.title("交易行购买记录")
    window.minsize(680, 360)
    window.columnconfigure(0, weight=1)
    window.rowconfigure(0, weight=1)
    tabs = ttk.Notebook(window)
    tabs.grid(sticky="nsew", padx=12, pady=(12, 8))
    detail_page = ttk.Frame(tabs, padding=10)
    sweep_page = ttk.Frame(tabs, padding=10)
    tabs.add(detail_page, text="购买明细（启动以来）")
    tabs.add(sweep_page, text="本次扫货汇总")
    details, detail_status = _history_table(detail_page, (
        ("time", "成交确认时间", 151, "w"), ("source", "来源", 76, "center"),
        ("kind", "类型", 58, "center"), ("name", "商品", 196, "w"),
        ("count", "成交数量", 72, "e"), ("price", "单价 / 出价上限", 118, "e"),
    ))
    summary, summary_status = _history_table(sweep_page, (
        ("kind", "类型", 70, "center"), ("name", "商品", 280, "w"),
        ("count", "成交数量", 116, "e"), ("orders", "成交笔数", 116, "e"),
    ))
    ttk.Button(window, text="关闭", command=window.destroy).grid(row=1, column=0, sticky="e", padx=12, pady=(0, 12))
    window.bind("<Escape>", lambda _event: window.destroy())
    shown_entries = 0
    shown_summary = None

    def refresh() -> None:
        nonlocal shown_entries, shown_summary
        entries, started, totals = history.snapshot(shown_entries)
        keep_top = details.yview()[0] == 0
        for entry in entries:
            name = f"{entry.name}（封）" if entry.is_equip and entry.sealed is True else entry.name
            details.insert("", 0, values=(entry.at.strftime("%m-%d %H:%M:%S"), entry.source,
                "装备" if entry.is_equip else "道具", name, entry.count,
                f"{entry.price:,}" if entry.is_equip else f"≤ {entry.price:,}"))
        shown_entries += len(entries)
        detail_status.set(f"当前角色 · 助手启动以来确认成交 {shown_entries} 笔" if shown_entries
                          else "当前角色 · 暂无已确认的购买记录")
        if keep_top and entries:
            details.yview_moveto(0)
        if (started, totals) != shown_summary:
            shown_summary = started, totals
            summary.delete(*summary.get_children())
            for (is_equip, _config_id, name), (count, orders) in sorted(
                    totals.items(), key=lambda pair: (-pair[1][0], pair[0][2])):
                summary.insert("", "end", values=("装备" if is_equip else "道具", name, count, orders))
            if started is None:
                summary_status.set("本次启动后还没有开启过扫货")
            else:
                quantity = sum(count for count, _ in totals.values())
                orders = sum(orders for _, orders in totals.values())
                summary_status.set(f"自 {started:%m-%d %H:%M:%S} 开启 · 成交 {quantity} 件，共 {orders} 笔")

    refresh()
    return window, refresh


def show_resell_history(parent: tk.Misc, history: TradingResellHistory):
    window = tk.Toplevel(parent)
    window.withdraw()
    window.transient(parent)
    window.title("交易行售出统计")
    window.minsize(760, 380)
    window.columnconfigure(0, weight=1)
    window.rowconfigure(0, weight=1)
    tabs = ttk.Notebook(window)
    tabs.grid(sticky="nsew", padx=12, pady=(12, 8))
    detail_page = ttk.Frame(tabs, padding=10)
    listing_page = ttk.Frame(tabs, padding=10)
    summary_page = ttk.Frame(tabs, padding=10)
    tabs.add(detail_page, text="售出明细（启动以来）")
    tabs.add(listing_page, text="挂单明细（启动以来）")
    tabs.add(summary_page, text="本次转卖汇总")
    details, detail_status = _history_table(detail_page, (
        ("time", "售出确认时间", 151, "w"), ("name", "售出商品", 238, "w"),
        ("count", "数量", 60, "e"), ("income", "入账通宝", 96, "e"),
        ("order", "订单通宝", 96, "e"), ("tax", "交易税", 82, "e"),
    ))
    listings, listing_status = _history_table(listing_page, (
        ("time", "挂单确认时间", 151, "w"), ("name", "挂单商品", 238, "w"),
        ("count", "数量", 60, "e"), ("price", "挂单单价", 96, "e"),
        ("total", "挂单总额", 108, "e"),
    ))
    summary, summary_status = _history_table(summary_page, (
        ("name", "商品", 320, "w"), ("count", "售出数量", 116, "e"),
        ("orders", "售出笔数", 116, "e"),
    ))
    ttk.Button(window, text="关闭", command=window.destroy).grid(row=1, column=0, sticky="e", padx=12, pady=(0, 12))
    window.bind("<Escape>", lambda _event: window.destroy())
    shown_entries = 0
    shown_listings = 0
    shown_run = None

    def refresh() -> None:
        nonlocal shown_entries, shown_listings, shown_run
        entries, started, run_summary = history.snapshot(shown_entries)
        keep_top = details.yview()[0] == 0
        for entry in entries:
            items_text = "、".join(f"{name}×{count}" for name, count in entry.items) or entry.title
            details.insert("", 0, values=(
                entry.at.strftime("%m-%d %H:%M:%S"), items_text, entry.count,
                f"{entry.income:,}", f"{entry.order_total:,}", f"{entry.tax:,}"))
        shown_entries += len(entries)
        all_entries, _, _ = history.snapshot(0)
        total_count = sum(entry.count for entry in all_entries)
        total_income = sum(entry.income for entry in all_entries)
        detail_status.set(
            f"当前角色 · 助手启动以来售出 {total_count} 件，入账通宝 {total_income:,}" if all_entries
            else "当前角色 · 暂无售出统计")
        if keep_top and entries:
            details.yview_moveto(0)
        listing_entries = history.listings_snapshot(shown_listings)
        keep_listing_top = listings.yview()[0] == 0
        for entry in listing_entries:
            listings.insert("", 0, values=(
                entry.at.strftime("%m-%d %H:%M:%S"), entry.name, entry.count,
                f"{entry.price:,}", f"{entry.total:,}"))
        shown_listings += len(listing_entries)
        all_listings = history.listings_snapshot(0)
        listing_status.set(
            f"当前角色 · 助手启动以来挂单 {len(all_listings)} 笔，共 "
            f"{sum(entry.count for entry in all_listings)} 件" if all_listings
            else "当前角色 · 暂无挂单记录")
        if keep_listing_top and listing_entries:
            listings.yview_moveto(0)
        if (started, run_summary) != shown_run:
            shown_run = (started, run_summary)
            summary.delete(*summary.get_children())
            for name, (count, orders) in sorted(
                    run_summary["totals"].items(), key=lambda pair: (-pair[1][0], pair[0])):
                summary.insert("", "end", values=(name, count, orders))
            if started is None:
                summary_status.set("本次启动后还没有开启过低吸高抛")
            else:
                summary_status.set(
                    f"自 {started:%m-%d %H:%M:%S} 开启 · 售出 {run_summary['count']} 件，"
                    f"共 {run_summary['orders']} 笔 · 入账通宝 {run_summary['income']:,}"
                    f"（订单 {run_summary['order_total']:,}，交易税 {run_summary['tax']:,}）")

    refresh()
    return window, refresh
