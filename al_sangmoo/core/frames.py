"""Shared helpers for price DataFrames coming back from data vendors."""
import pandas as pd


def flatten_price_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Collapse yfinance's two-level (field, ticker) columns to plain field names, in place.

    yfinance returns MultiIndex columns even for a single ticker. The level holding
    "Close" is kept: level 0 in the default layout, level 1 with group_by="ticker".
    Frames whose columns are already flat are returned untouched.
    """
    columns = df.columns
    if isinstance(columns, pd.MultiIndex):
        ticker_first = (
            columns.nlevels > 1
            and "Close" not in columns.get_level_values(0)
            and "Close" in columns.get_level_values(1)
        )
        if ticker_first:
            df.columns = columns.get_level_values(1)
        else:
            df.columns = columns.get_level_values(0)
    return df
