import re

_QUANTITY = r"\d+(?:[.,]\d+)?"
_UNIT = r"г|грамм(?:а|ов)?|мл|миллилитр(?:а|ов)?"
_PORTION_CORRECTION = re.compile(
    rf"\s*(?:(?:точнее|поправка|уточнение)\s*[:,]?\s*)?"
    rf"(?:(?:в\s+(?P<slot>завтраке|обеде|ужине|перекусе)\s+)?было\s+|"
    rf"(?:выпил[аи]?|съел[аи]?)\s+вс[её]-таки\s+|"
    rf"(?:поменяй|измени|исправь)\s+на\s+)?"
    rf"(?:не\s+{_QUANTITY}\s*(?:{_UNIT})?\s*,?\s+а\s+)?"
    rf"(?:ровно\s+)?(?P<amount>{_QUANTITY})\s*(?:ровно\s+)?(?P<unit>{_UNIT})(?:\s+ровно)?"
    rf"(?:\s+(?P<name>[а-яёa-z][а-яёa-z0-9 -]{{1,60}}?))?[.!\s]*", re.IGNORECASE)


def named_change(text):
    match = re.fullmatch(
        rf"(?:слушай[, ]+)?(?:я ошиб(?:ся|лась)[,. ]+)?([а-яёa-z][а-яёa-z -]{{1,55}}?)\s+было\s+не\s+"
        rf"({_QUANTITY})\s*(?:г|грамм(?:а|ов)?)?\s*,?\s+а\s+({_QUANTITY})\s*(?:г|грамм(?:а|ов)?)?[.!]*",
        text.strip(), re.I)
    if match:
        name = match[1].casefold().strip()
        old, new = (float(x.replace(',', '.')) for x in match.groups()[1:])
        if 0 < old <= 20000 and 0 < new <= 20000:
            return name, old, new
    return None


def corrected_portion(text):
    match = _PORTION_CORRECTION.fullmatch(text)
    if match:
        if match["name"] and not re.search(
                r"^\s*(?:точнее|поправка|уточнение|было|не|в\b|(?:съел|выпил)[аи]?\s+вс[её]-таки)", text, re.I):
            return None
        amount = float(match["amount"].replace(",", "."))
        if 0 < amount <= 20000:
            unit = "мл" if match["unit"].casefold().startswith("м") else "г"
            return amount, unit, match["name"], match["slot"]
    return None


def is_followup(text):
    if re.match(r"\s*(?:к\s+этому\s+(?:добавь|добавить)|"
                r"добавь\s+(?:туда|к\s+этому)|именно\s+\d+)\b", text, re.IGNORECASE):
        return True
    return bool(re.match(r"\s*(?:(?:небольшое|маленькое|важное|ещ[её] одно)\s+)?"
                         r"(?:уточнен[иь][ея]|уточняю|уточню|уточни|поправка|поправлю|точнее|на самом деле)\b",
                         text, re.IGNORECASE))


def is_quick_followup(text):
    correction = corrected_portion(text)
    return bool(correction and not correction[3]) or bool(re.match(
        r"\s*(?:"
        r"и\s+без\s+\S|без\s+[а-яё-]+(?:\s+[а-яё-]+)?[.!]?\s*$|"
        r"(?:и\s+)?в\s+(?:пачке|упаковке|коробке)\s+"
        r"(?:(?:было|был[аи]|всего|оказалось|оказались|на самом деле)\s+)*\d+\b|"
        r"(?:и\s+ещ[её]|плюс)\s+\S|не\s+\d+[^\n]{0,40},?\s+а\s+\d+\b"
        r")", text, re.IGNORECASE))
