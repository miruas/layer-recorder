# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from layer_core.configuration import profile,validate_config
from layer_core.hardware import capture_command,render_device,devices

class Profiles(unittest.TestCase):
    def test_native_kms_uses_matching_client_only_for_monitor_video(self):
        from layer_core.hardware import video_program, gsr_program
        cfg=profile('auto')
        info={'display_server':'wayland'}
        with patch('layer_core.hardware._system_kms_client',return_value='/usr/bin/gpu-screen-recorder'), patch.dict('os.environ',{'LAYER_FLATPAK':''}), patch('layer_core.hardware.Path.exists',return_value=False):
            self.assertEqual(video_program(cfg,info,'DP-3'),'/usr/bin/gpu-screen-recorder')
            self.assertEqual(video_program(cfg,info,'portal'),gsr_program(cfg))
            self.assertEqual(video_program(cfg,{},'DP-3'),gsr_program(cfg))
            with patch.dict('os.environ',{'LAYER_FLATPAK':'1'}):
                self.assertEqual(video_program(cfg,info,'DP-3'),gsr_program(cfg))
            cfg['gsr_binary']='/custom/gsr'
            self.assertEqual(video_program(cfg,info,'DP-3'),'/custom/gsr')

    def test_each_vendor_profile_validates(self):
        for vendor in ('auto','nvidia','amd','intel'):self.assertEqual(validate_config(profile(vendor))['gpu_vendor'],vendor)
    def test_invalid_config_does_not_silently_change_hardware(self):
        for values in ({'gpu_vendor':'other'},{'fps':True},{'fps':0},{'buffer':60},{'render_device':'/tmp/not-a-device'},{'unknown':1},{'auto_replay':'yes'},{'capture_backend':'wf-recorder'}):
            with self.subTest(values=values),self.assertRaises(ValueError):validate_config(values)
    def test_nvidia_amd_intel_gsr_use_native_gpu_without_cpu_fallback(self):
        for vendor in ('nvidia','amd','intel'):
            args,backend=capture_command({'name':'DP-test'},profile(vendor),{'DP-test'},{'vendor':vendor,'codecs':['h264']},Path('/missing'))
            self.assertEqual(args[args.index('-encoder')+1],'gpu');self.assertEqual(args[args.index('-fallback-cpu-encoding')+1],'no');self.assertEqual(backend,'GPU Screen Recorder')
    def test_absent_direct_source_is_rejected_without_wf_recorder_fallback(self):
        with self.assertRaisesRegex(RuntimeError,'automatic wf-recorder fallback was removed'):
            capture_command({'name':'SYNTHETIC-ABSENT'},profile('amd'),set(),{'vendor':'amd','codecs':['h264']})
    def test_portal_capture_opt_in_restores_the_portal_session(self):
        args,backend=capture_command({'name':'portal'},profile('amd'),{'portal'},{'vendor':'amd','codecs':['h264']})
        self.assertEqual(args[args.index('-restore-portal-session')+1],'yes');self.assertEqual(backend,'GPU Screen Recorder')
    def test_explicit_vendor_cannot_select_a_different_device(self):
        with self.assertRaises(RuntimeError):render_device(profile('intel'),[{'vendor':'amd','device':'/dev/dri/renderD129'}])
        cfg=profile('amd');cfg['render_device']='/dev/dri/renderD128'
        with self.assertRaises(RuntimeError):render_device(cfg,[{'vendor':'amd','device':'/dev/dri/renderD129'}])
    def test_sysfs_vendor_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for index,vendor in enumerate(('0x10de','0x1002','0x8086')):
                p=root/f'renderD{128+index}'/'device';p.mkdir(parents=True);(p/'vendor').write_text(vendor)
            self.assertEqual([d['vendor'] for d in devices(root)],['nvidia','amd','intel'])
    def test_capture_quality_preset_uses_qp_and_custom_uses_cbr_bitrate(self):
        cfg=profile('amd')
        cfg['capture_quality']='high'
        args,_=capture_command({'name':'DP-test'},cfg,{'DP-test'},{'vendor':'amd','codecs':['h264']})
        self.assertEqual(args[args.index('-bm')+1],'qp');self.assertEqual(args[args.index('-q')+1],'high')
        cfg['capture_quality']='custom';cfg['bitrate']=51000
        args,_=capture_command({'name':'DP-test'},cfg,{'DP-test'},{'vendor':'amd','codecs':['h264']})
        self.assertEqual(args[args.index('-bm')+1],'cbr');self.assertEqual(args[args.index('-q')+1],'51000')
    def test_exact_hdr_codecs_are_preserved_and_auto_skips_codec_check(self):
        for codec in ('hevc_10bit','hevc_hdr','av1_10bit','av1_hdr'):
            with self.subTest(codec=codec):
                cfg=profile('amd');cfg['capture_codec']=codec
                args,_=capture_command({'name':'DP-test'},cfg,{'DP-test'},{'vendor':'amd','codecs':[codec]})
                self.assertEqual(args[args.index('-k')+1],codec)
        cfg=profile('amd');cfg['capture_codec']='auto'
        args,_=capture_command({'name':'DP-test'},cfg,{'DP-test'},{'vendor':'amd','codecs':[]})
        self.assertEqual(args[args.index('-k')+1],'auto')
    def test_unadvertised_hdr_codec_is_rejected_without_downgrade(self):
        cfg=profile('amd');cfg['capture_codec']='hevc_hdr'
        with self.assertRaisesRegex(RuntimeError,'does not advertise hevc_hdr'):
            capture_command({'name':'DP-test'},cfg,{'DP-test'},{'vendor':'amd','codecs':['hevc']})
