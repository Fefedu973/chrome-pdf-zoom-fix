"""Execute a synthetic PDF viewer before and after patching its DataPack."""

import json
import shutil
import subprocess
import unittest

import patch_pdf_zoom as zoom


NODE = shutil.which("node")

# Change all phase numbers to catch dependencies on the original wire values.
VIEWER = b"""
const assert = require("node:assert/strict");
var PinchPhase;
(function(PinchPhase){
  PinchPhase[PinchPhase["NONE"]=10]="NONE";
  PinchPhase[PinchPhase["START"]=11]="START";
  PinchPhase[PinchPhase["UPDATE_ZOOM_OUT"]=12]="UPDATE_ZOOM_OUT";
  PinchPhase[PinchPhase["UPDATE_ZOOM_IN"]=13]="UPDATE_ZOOM_IN";
  PinchPhase[PinchPhase["END"]=14]="END"
})(PinchPhase||(PinchPhase={}));

class Viewport {
  pinchPhase_=PinchPhase.NONE;
  get pinchPhase(){return this.pinchPhase_}
  onPinchStart_(){this.pinchPhase_=PinchPhase.START}
  onPinchUpdate_(direction){
    this.pinchPhase_=direction==="out"?PinchPhase.UPDATE_ZOOM_OUT:PinchPhase.UPDATE_ZOOM_IN;
  }
  onPinchEnd_(){this.pinchPhase_=PinchPhase.END}
}

class PluginController {
  constructor(viewport, plugin){this.viewport_=viewport;this.plugin_=plugin}
  beforeZoom(){
    this.postMessage_({type:"stopScrolling"});
    if(this.viewport_.pinchPhase===PinchPhase.START){
      const pinchPhase=this.viewport_.pinchPhase;
      this.postMessage_({type:"viewport",userInitiated:true,zoom:1,pinchPhase:pinchPhase});
    }
  }
  afterZoom(){
    const pinchPhase=this.viewport_.pinchPhase;
    this.postMessage_({
      type:"viewport",userInitiated:true,zoom:1.75,layoutOptions:{direction:2},
      xOffset:34,yOffset:67,pinchPhase:pinchPhase,
      pinchX:31,pinchY:42,pinchVectorX:5,pinchVectorY:-6
    });
  }
  postMessage_(message){assert(this.plugin_);this.plugin_.postMessage(message)}
}
"""

EXERCISE = b"""
const messages = [], phases = [];
const viewport = new Viewport();
const controller = new PluginController(viewport, {
  postMessage(message){messages.push(message)}
});
controller.afterZoom();
viewport.onPinchStart_();
controller.beforeZoom();
for (const direction of ["in", "in", "out"]) {
  viewport.onPinchUpdate_(direction);
  controller.afterZoom();
  phases.push(viewport.pinchPhase);
}
viewport.onPinchEnd_();
controller.afterZoom();
controller.postMessage_({type:"other",pinchPhase:PinchPhase.UPDATE_ZOOM_IN});
console.log(JSON.stringify({messages, phases}));
"""


@unittest.skipUnless(NODE, "Node.js is required to exercise the JavaScript viewer")
class ViewerBehaviorTests(unittest.TestCase):
    def run_viewer(self, script):
        run = subprocess.run(
            [NODE, "-"], input=script + EXERCISE, capture_output=True, timeout=10
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode(errors="replace"))
        return json.loads(run.stdout)

    def test_only_outgoing_zoom_in_viewports_change(self):
        packed, _ = zoom.patch_bytes(zoom.repack(1, [(20, VIEWER)], b""))
        _, resources, _ = zoom.unpack(packed)
        expected = self.run_viewer(VIEWER)
        self.assertEqual(expected["phases"], [13, 13, 12])
        messages = expected["messages"]
        self.assertEqual([m.get("pinchPhase") for m in messages],
                         [10, None, 11, 13, 13, 12, 14, 13])
        for message in messages:
            if message["type"] == "viewport" and message.get("pinchPhase") == 13:
                message["pinchPhase"] = 14
        self.assertEqual(self.run_viewer(dict(resources)[20]), expected)
