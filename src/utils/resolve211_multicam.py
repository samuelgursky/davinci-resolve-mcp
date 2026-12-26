"""Native multicam options and all-or-nothing input resolution (not transactionality)."""
import math

ENUMS = {
    'angleSyncMode': tuple('MULTICAM_ANGLE_SYNC_'+v for v in ('IN','OUT','TIMECODE','AUDIO','MARKER')),
    'angleNameMode': tuple('MULTICAM_ANGLE_NAME_'+v for v in ('SEQUENTIAL','ANGLE','CAMERA','CLIP','FILE')),
    'multicamAudioMode': tuple('MULTICAM_AUDIO_'+v for v in ('ADAPTIVE','SOURCE','REFERENCE','ALL')),
    'detectSameCameraClipsMode': ('MULTICAM_DETECT_NONE',) + tuple('MULTICAM_DETECT_BY_'+v for v in ('CAMERA_NUMBER','ANGLE','REEL_NUMBER','REEL_NAME','ROLL_CARD')),
    'channelConfig': ('AUDIO_SYNC_CHANNEL_AUTOMATIC','AUDIO_SYNC_CHANNEL_MIX'),
}
BOOLS = {'splitAtGaps','useFullClipExtents','createBinForSourceClips'}
STRINGS = {'name','startTimecode'}
GRADES = ('FLATTEN_MULTICAM_COPY_GRADE','FLATTEN_MULTICAM_RETAIN_GRADE_FROM_ANGLE')


def _native_constant(resolve, name):
    # An older or disconnected binding can raise instead of returning None.
    try:
        value = getattr(resolve, name, None)
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except Exception:
        pass
    return None


def resolve_constant(r, value, names):
    if isinstance(value,str):
        if value not in names:
            return None, 'Unknown constant: '+value
        native = _native_constant(r, value)
        if native is None:
            return None, 'Constant unavailable: '+value
        return native,None
    if type(value) in (int,float):
        try:
            if math.isfinite(value) and int(value)==value:
                return value,None
        except OverflowError:
            pass
    return None,'Use a documented constant name or integral native constant value'


def normalize_options(r, options, *, all_modes=None):
    """The options with named constants resolved, or (None, what is wrong)."""
    if not isinstance(options,dict):
        return None, 'options must be a dictionary'
    if set(options)-(set(ENUMS)|BOOLS|STRINGS|{'frameRate'}):
        return None, 'Unknown multicam option'
    normalized=dict(options)
    for key,value in options.items():
        if key in BOOLS:
            if type(value) is not bool:
                return None, key+' must be a boolean'
        elif key in STRINGS:
            if not isinstance(value,str) or not value.strip():
                return None, key+' must be a non-empty string'
        elif key=='frameRate':
            try:
                valid=type(value) in (int,float) and math.isfinite(value) and value>0
            except OverflowError:
                valid=False
            if not valid:
                return None, 'frameRate must be a positive finite number'
        elif key in ENUMS:
            normalized[key],error=resolve_constant(r,value,ENUMS[key])
            if error:
                return None, key+': '+error
            if key == "multicamAudioMode" and all_modes is not None and normalized[key] not in all_modes:
                # Remember ALL when the binding supplies it, even if a later read fails.
                native = normalized[key] if value == "MULTICAM_AUDIO_ALL" else _native_constant(r, "MULTICAM_AUDIO_ALL")
                if native is not None:
                    all_modes.add(native)
    return normalized, None


def creation_refusal(clips):
    """Studio 21.2.2.9 on Windows exited during ALL with a standalone WAV."""
    for index, clip in enumerate(clips, 1):
        try:
            kind = clip.GetClipProperty("Type")
        except Exception:
            kind = None
        if kind == "Audio":
            return (f"Input {index} is standalone audio. All Channels with standalone audio can crash Resolve. "
                    "Choose a supported audio mode explicitly.")
        if kind not in ("Video", "Video + Audio"):
            return (f"Input {index} could not be verified as video. All Channels requires known video inputs. "
                    "Choose a supported audio mode explicitly.")
    return None


def create_multicam(r, mp, clip_ids, options, find_clip):
    if not isinstance(clip_ids,list) or not clip_ids or any(not isinstance(i,str) or not i for i in clip_ids):
        return {'error':'clip_ids must be a non-empty list of media-pool unique IDs'}
    if len(set(clip_ids))!=len(clip_ids):
        return {'error':'clip_ids must not contain duplicates'}
    all_modes = {3}
    normalized,error=normalize_options(r,options,all_modes=all_modes)
    if error:
        return {'error':error}
    root=mp.GetRootFolder()
    clips=[find_clip(root,i) for i in clip_ids]
    if any(c is None for c in clips):
        return {'error':'One or more clip_ids were not found; no multicam was created'}
    if normalized.get('multicamAudioMode') in all_modes:
        refusal = creation_refusal(clips)
        if refusal:
            return {"success": False, "error": refusal}
    created=mp.CreateMulticamClip(clips,normalized)
    if not created:
        return {'success':False,'clips':[]}
    return {'success':True,'clips':[{'id':c.GetUniqueId(),'name':c.GetName()} for c in created]}
