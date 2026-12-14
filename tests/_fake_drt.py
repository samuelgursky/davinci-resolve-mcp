"""A timeline archive shaped like the ones Resolve exports: project.xml, the pool
folder that names the timeline, and one SeqContainer holding its tracks."""
import zipfile
from xml.sax.saxutils import escape

_KINDS = (("video", "VideoTrackVec", "Sm2TiVideoClip"), ("audio", "AudioTrackVec", "Sm2TiAudioClip"),
          ("subtitle", "SubtitleTrackVec", "Sm2TiGenerator"))


def write_drt(path, name, tracks=(), *, sequence="seq-1", transitions=0, pool_names=None):
    """`tracks` is [(track type, clip count)]; `transitions` are added to each video track."""
    body = []
    for kind, vector, tag in _KINDS:
        rows = ""
        for clips in (count for track_kind, count in tracks if track_kind == kind):
            # Resolve writes element names with a double colon, which is not valid XML.
            item = f"<Element><{tag}><ListMgt::LmVersion/><Name>clip</Name></{tag}></Element>"
            items = item * clips
            if kind == "video":
                items += "<Element><Sm2TiTransition/></Element>" * transitions
            rows += (f"<Element><Sm2TiTrack><Sequence>{sequence}</Sequence><Items>{items}</Items>"
                     "</Sm2TiTrack></Element>")
        body.append(f"<{vector}>{rows}</{vector}>")
    pool = "".join(
        f"<Element><Sm2MpTimelineClip><Name>{escape(pool_name)}</Name><Sequence>"
        f'<Sm2Sequence DbId="{sequence if index == 0 else index}"/></Sequence></Sm2MpTimelineClip></Element>'
        for index, pool_name in enumerate(pool_names or [name]))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("project.xml", "<SM_Project/>")
        out.writestr("MediaPool/Master/MpFolder.xml", f"<Sm2MpFolder><MpItemVec>{pool}</MpItemVec></Sm2MpFolder>")
        out.writestr("SeqContainer/one.xml",
                     '<?xml version="1.0" encoding="UTF-8"?>\n<Sm2SequenceContainer>' + "".join(body)
                     + "</Sm2SequenceContainer>")
