"""Public prediction format shared by the terminal, JSONL export and Tk view."""


def _whole_numbers(value):
    if isinstance(value, float):
        return round(value)
    if isinstance(value, dict):
        return {key: _whole_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_whole_numbers(item) for item in value]
    return value


def output_record(raw):
    record = dict(raw)
    record["weight_lp_pct"] = round(100 * record.pop("weight_lp"))
    return _whole_numbers(record)
