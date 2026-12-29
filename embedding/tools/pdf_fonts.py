"""글자가 암호처럼 깨져 나오는 PDF 를 원래 글자로 되돌립니다.

PDF 는 글자를 '글꼴 안의 그림 번호'로 저장하고, 그 번호가 어떤 글자인지 알려 주는 표(ToUnicode)를 따로 둡니다.
이 표가 빠진 PDF 에서는 화면에는 멀쩡히 보여도 글자를 꺼내면 엉뚱한 글자가 나옵니다. 대만 중국어 보고서의
약 1/3 이 이런 상태입니다. (2026-12-28 표본 92건 중 34건)

다행히 많이 쓰는 글꼴은 그림 번호가 일정한 순서라서 계산으로 되돌릴 수 있습니다.
- ETen 계열 중국어 글꼴 : Big5 문자표 순서와 같다.  Ϧљ → 公司,  ဠ٣཮ → 董事會
- Times/Arial 등        : 아스키 번호에서 29를 뺀 값.  7LWOH → Title
- Calibri               : 고정된 번호표.              ZĞŵƵŶĞƌĂƚŝŽŶ → Remuneration
되돌린 결과가 실제 단어로 읽히는지 확인하고, 읽히지 않으면 그 글꼴의 글은 버립니다. (쓰레기 벡터 방지)

라이브러리
- bytes.decode("cp950") : Big5(대만 문자 코드) 바이트를 유니코드 글자로 바꾸는 파이썬 내장 기능
"""
import re
from collections import defaultdict

_ENGLISH = re.compile(r"\b(?:the|of|and|to|in|for|is|on|by|as|with|or|at|from|company|total|note|year|date|name|director|"
                      r"income|assets|cash|other|share|shares|financial|december|board|management|business)\b", re.I)
# 재무 보고서에 아주 흔한 번체 글자. 되돌린 글에 이것이 충분히 들어 있어야 성공으로 본다
_CHINESE = set("的一不公司年月日本之及董事有會股人為資金額表報財務合業其於以計期中產經理部制投東國管上大用他")


def _big5_order():
    """Big5 문자표를 앞에서부터 세어 {그림 번호: 글자}를 만듭니다. 번호 499 가 첫 글자(전각 공백)입니다."""
    table, number = {}, 499
    for high in range(0xA1, 0xFA):
        for low in [*range(0x40, 0x7F), *range(0xA1, 0xFF)]:        # Big5 의 둘째 바이트는 이 두 구간만 쓴다
            code = high << 8 | low
            if 0xA3C0 <= code < 0xA440 or 0xC67F <= code < 0xC940 or code > 0xF9D5:
                continue                                            # 글자가 배정되지 않은 구간
            for name in ("cp950", "big5hkscs"):
                try:
                    table[number] = bytes([high, low]).decode(name)
                    break
                except UnicodeDecodeError:
                    pass
            number += 1
    return table


_BIG5 = _big5_order()
_CALIBRI = dict(zip([4, 17, 18, 24, 28, 38, 39, 44, 47, 58, 60, 62, 68, 69, 75, 87, 89, 90, 94, 100, 104, 115, 116, 121, 122, 127],
                    "ABCDEFGHIJKLMNOPQRSTUVWXYZ")) | \
    dict(zip([258, 271, 272, 282, 286, 296, 336, 346, 349, 361, 364, 367, 373, 374, 381, 393, 395, 396, 400, 410, 437, 448, 449,
              454, 455, 460], "abcdefghijklmnopqrstuvwxyz")) | {1004 + i: str(i) for i in range(10)} | \
    {3: " ", 32: " ", 853: ",", 854: ";", 855: ":", 856: ".", 59: "(", 895: ")", 882: "-", 876: "/", 415: "ti", 425: "tt"}


def big5(text):
    out = []
    for c in text:
        n = ord(c)
        if n >= 499:
            out.append(_BIG5.get(n, c))
        elif n == 380:
            out.append("○")                 # 一○六年度 처럼 숫자 0 으로 쓰는 동그라미
        elif n >= 128:
            continue                        # 글꼴 전용 빈칸·장식
        else:
            # 같은 글꼴의 영문·숫자는 아스키보다 1 큰 번호를 쓴다.  219 → 108,  '!' → 빈칸
            out.append(chr(n - 1) if n > 32 else c)
    return "".join(out)


def shift29(text):
    return "".join(chr(ord(c) + 29) if c != " " and ord(c) + 29 < 127 else c for c in text)


def calibri(text):
    return "".join(_CALIBRI.get(ord(c), "") for c in text)


def drop(_text):
    return ""


def _reads_english(text, per_letters=60):
    """영어 기본 단어가 글자 per_letters 개마다 하나 이상 나오면 영어로 읽힌다고 봅니다."""
    letters = sum(c.isalpha() for c in text)
    return letters >= 40 and len(_ENGLISH.findall(text)) * per_letters >= letters


def _reads_chinese(text):
    han = [c for c in text if "\u4e00" <= c <= "\u9fff"]
    return len(han) >= 10 and sum(c in _CHINESE for c in han) >= 0.12 * len(han)


def choose(text):
    """글꼴 하나로 쓰인 글 전체를 보고 되돌리는 방법을 고릅니다. 정상이면 None."""
    solid = [c for c in text if not c.isspace()]
    if len(solid) < 20:
        return None
    # 라틴 확장·그리스·키릴·인도 문자 등. 이 보고서들에는 원래 거의 나오지 않는다
    strange = sum("\u0180" <= c <= "\u1fff" or "\ue000" <= c <= "\uf8ff" or c == "\ufffd" for c in solid) / len(solid)
    if strange > 0.25:
        if _reads_chinese(big5(text)):
            return big5
        if _reads_english(calibri(text), 30):
            return calibri
        return drop
    han = sum("\u3040" <= c <= "\u30ff" or "\u3400" <= c <= "\u9fff" for c in solid) / len(solid)
    if han < 0.05 and not _reads_english(text):
        if _reads_english(shift29(text), 30):
            return shift29
        accented = sum("\x80" <= c <= "\u024f" or c in "¢¬\"#$&@[\\]^_`{|}~" for c in solid) / len(solid)
        if accented > 0.3 and len(solid) >= 50:
            return drop
        # 'X&+ KL(EUV+0)EK0' 처럼 아스키 글자와 기호가 뒤섞인 경우. 숫자가 대부분인 글꼴(표)은 건드리지 않는다
        symbols = sum(c in "\"#&'*+;<=>?@[\\]^_`{|}~!" for c in solid) / len(solid)
        letters = sum(c.isalpha() for c in solid) / len(solid)
        if len(solid) >= 150 and symbols > 0.08 and letters > 0.2 and not _reads_english(text, 300):
            return drop
    return None


def base_name(font):
    """ABCDEF+DFKaiShu → DFKaiShu. 앞의 여섯 글자는 PDF 를 만들 때 붙는 임의의 꼬리표."""
    return re.sub(r"^[A-Z]{6}\+", "", font)


def repair(pages):
    """pages: [[(줄 정보, [span, ...]), ...], ...].  span["text"] 를 제자리에서 고칩니다.

    반환: (고친 글꼴 이름 목록, 쪽마다 버린 글자의 비율)
    """
    text = defaultdict(list)
    for lines in pages:
        for _, spans in lines:
            for s in spans:
                text[s["font"]].append(s["text"])
    fix = {font: choose("".join(parts)) for font, parts in text.items()}
    # 같은 글꼴이 여러 조각으로 나뉘어 들어 있으면, 숫자만 든 조각은 스스로 판단할 수 없으므로 형제 조각을 따른다
    family = {base_name(f) for f, how in fix.items() if how is big5}
    for font, parts in text.items():
        joined = "".join(parts)
        if fix[font] is None and base_name(font) in family and joined.isascii() and "!" in joined:
            fix[font] = big5
    lost = []
    for lines in pages:
        total = gone = 0
        for _, spans in lines:
            for s in spans:
                how, n = fix[s["font"]], len(s["text"].strip())
                total += n
                if how:
                    s["text"] = how(s["text"])
                    gone += n if how is drop else 0
        lost.append(gone / total if total else 0)
    return sorted({base_name(f) for f, how in fix.items() if how and how is not drop}), lost
