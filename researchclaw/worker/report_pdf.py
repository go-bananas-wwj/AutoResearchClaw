"""Typeset the reviewed run record; this is never routed to paper delivery."""

from __future__ import annotations

import argparse
import hashlib
import tempfile
from pathlib import Path

from researchclaw.ideation.store import fingerprint
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.research_loop.latex import compile_tex
from researchclaw.worker.closeout import verified_record


PREAMBLE = r"""\documentclass[UTF8,12pt,fontset=fandol]{ctexart}
\usepackage[a4paper,left=20mm,right=20mm,top=21mm,bottom=21mm]{geometry}
\usepackage{xcolor,fontspec,fancyhdr}
\setmainfont{Latin Modern Sans}
\setmonofont{Latin Modern Mono}
\definecolor{ink}{HTML}{133643}
\definecolor{muted}{HTML}{476072}
\definecolor{accent}{HTML}{00756A}
\definecolor{wash}{HTML}{EBF5F1}
\definecolor{amber}{HTML}{944B17}
\definecolor{rust}{HTML}{CD6E31}
\pagestyle{fancy}\fancyhf{}\renewcommand{\headrulewidth}{0pt}
\fancyhead[L]{\small\color{accent}\bfseries RESEARCHCLAW\quad /\quad 实验核验记录}
\fancyhead[R]{\small\color{amber}研究已停止\quad 仅供内部核验}
\fancyfoot[L]{\color{muted}\scriptsize\ttfamily RUNIDENTITY}
\fancyfoot[R]{\color{muted}\scriptsize\thepage}
\setlength{\headheight}{17pt}\setlength{\parindent}{0pt}
\setlength{\parskip}{4pt}\setlength{\emergencystretch}{4em}
\raggedbottom\sloppy\color{ink}\linespread{1.24}
\newcommand{\topline}[2]{\noindent\textcolor{accent}{\rule{\textwidth}{2pt}}\par\vspace{3mm}
{\color{accent}\bfseries #1}\par\vspace{1mm}{\fontsize{20}{26}\selectfont\bfseries #2\par}\vspace{4mm}}
\newcommand{\sub}[1]{\par\vspace{3mm}{\bfseries\color{accent}\large #1}\par}
\newcommand{\boxtext}[1]{\par\begingroup\setlength{\fboxsep}{10pt}\colorbox{wash}{\parbox{\dimexpr\linewidth-20pt\relax}{#1}}\endgroup\par}
\begin{document}
"""


def escaped(text):
    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "#": r"\#",
        "_": r"\_\allowbreak{}",
        "$": r"\$",
        "%": r"\%",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
        "×": r"$\times$",
        "≥": r"$\geq$",
        "≤": r"$\leq$",
        "Δ": r"$\Delta$",
        "−": "-",
        "→": r"$\rightarrow$",
        "±": r"$\pm$",
        "≈": r"$\approx$",
    }
    return "".join(replacements.get(c, c) for c in str(text).replace("\n", " "))


def document(data, record):
    fields = {k: escaped(v) for k, v in record["report"].items()}
    lines = [
        PREAMBLE.replace("RUNIDENTITY", escaped(data["run_id"])),
        r"\topline{项目停止记录}{" + fields["title"] + "}",
        r"\boxtext{" + fields["decision"] + "}",
        r"\sub{原研究问题}",
        fields["question"],
    ]
    if data.get("best"):
        best = data["best"]
        direction = {"maximize": "越高越好", "minimize": "越低越好"}[best["direction"]]
        lines += [
            r"\sub{正式节点记录}",
            escaped(f"{best['node']} · {best['metric_key']} = {best['metric']:.8g}（{direction}）"),
        ]
    elif data.get("stop"):
        lines += [r"\sub{停止回执}", escaped(data["stop"]["reason"])]
    lines += [
        r"\sub{已有实测与缺失}",
        fields["measurement"],
        r"\sub{限制与适用范围}",
        fields["limitations"],
        r"\sub{重新评价需要的证据}",
        fields["next_evidence"],
        r"\sub{报告核验}",
        escaped(record["review"]["assessment"]),
        r"\par\small\color{muted}内部记录。未生成投稿结论。生成时间（UTC）"
        + escaped(record["created"][:19].replace("T", " ")),
        r"\end{document}",
    ]
    return "\n".join(lines)


def export(dest):
    data = read_json(dest / "snapshot.json")
    if not isinstance(data, dict):
        raise ValueError("须先导出当前项目的核验快照")
    record, _ = verified_record(dest, data)
    with tempfile.TemporaryDirectory(dir=dest) as directory:
        folder = Path(directory)
        tex = document(data, record)
        (folder / "report.tex").write_text(tex, encoding="utf-8")
        result = compile_tex(folder, tex="report.tex", engine="xelatex")
        if not result["ok"] or not result["pages"]:
            raise ValueError("未能编译停止记录")
        if data != read_json(dest / "snapshot.json") or verified_record(dest, data)[0] != record:
            raise ValueError("编译期间报告发生变化")
        pdf = folder / "report.pdf"
        digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
        pdf.replace(dest / "report.pdf")
        write_json(
            dest / "report_binding.json",
            {
                "record_hash": fingerprint(record),
                "tex_hash": fingerprint(tex),
                "pdf_sha256": digest,
                "pages": result["pages"],
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    export(parser.parse_args().destination)
