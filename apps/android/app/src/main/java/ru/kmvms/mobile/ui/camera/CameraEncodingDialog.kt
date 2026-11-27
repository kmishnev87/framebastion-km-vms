package ru.kmvms.mobile.ui.camera

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowDropDown
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.Alignment
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import org.json.JSONObject
import ru.kmvms.mobile.R
import ru.kmvms.mobile.camera.EncoderDraft
import ru.kmvms.mobile.ui.Muted

@Composable fun CameraEncodingDialog(contract:JSONObject,dismiss:()->Unit,apply:(JSONObject)->Unit) {
    var draft by remember(contract){mutableStateOf(EncoderDraft.from(contract))}
    var confirm by remember{mutableStateOf(false)}
    val labels=mapOf("codec" to R.string.encoder_codec,"codec_profile" to R.string.encoder_profile,
        "resolution" to R.string.encoder_resolution,"fps" to R.string.encoder_fps,"bitrate_mode" to R.string.encoder_bitrate_mode,
        "bitrate" to R.string.encoder_bitrate,"iframe_interval" to R.string.encoder_iframe,"quality" to R.string.encoder_quality)
    AlertDialog(onDismissRequest=dismiss,title={Text(stringResource(R.string.camera_stream_settings))},text={
        BoxWithConstraints(Modifier.fillMaxWidth().heightIn(max=430.dp)) {
            val columns=if(maxWidth>=248.dp && LocalDensity.current.fontScale<=1.2f)2 else 1
            Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()),verticalArrangement=Arrangement.spacedBy(12.dp)){
                EncoderDraft.names.chunked(columns).forEach{pair->
                    Row(horizontalArrangement=Arrangement.spacedBy(10.dp)){
                        val labelLines=if(pair.any{it=="iframe_interval"} && columns>1)2 else 1
                        pair.forEach{key->
                            val writable=draft.meta(key).optBoolean("writable")
                            val options=draft.options(key)
                            val label=stringResource(labels.getValue(key))
                            EncoderField(label,draft[key],options,writable,labelLines,"encoder-"+key,Modifier.weight(1f)) {
                                draft=draft.change(key,it)
                            }
                        }
                    }
                }
                if(contract.optJSONArray("shared_profile_tokens")?.length()?.let{it>1}==true)
                    Text(stringResource(R.string.encoder_shared),color=Muted,style=MaterialTheme.typography.bodySmall)
            }
        }
    },confirmButton={TextButton(onClick={confirm=true},enabled=draft.valid()&&draft.diff().length()>0){Text(stringResource(R.string.apply_to_camera))}},
        dismissButton={TextButton(onClick=dismiss){Text(stringResource(R.string.close))}})
    if(confirm)AlertDialog(onDismissRequest={confirm=false},text={Text(stringResource(R.string.encoder_change_confirmation))},
        confirmButton={TextButton(onClick={confirm=false;apply(draft.diff());dismiss()}){Text(stringResource(R.string.apply))}},
        dismissButton={TextButton(onClick={confirm=false}){Text(stringResource(R.string.cancel))}})
}

@Composable private fun EncoderField(label:String,value:String,options:List<String>,writable:Boolean,
                                    labelLines:Int,tag:String,modifier:Modifier,change:(String)->Unit) {
    val shape=RoundedCornerShape(9.dp)
    val field=Modifier.fillMaxWidth().heightIn(min=56.dp).testTag(tag).semantics { contentDescription=label }
    Column(modifier,verticalArrangement=Arrangement.spacedBy(5.dp)) {
        Text(label,color=Muted,style=MaterialTheme.typography.labelMedium,minLines=labelLines)
        if(options.isNotEmpty() && writable) {
            var open by remember { mutableStateOf(false) }
            BoxWithConstraints {
                val fieldWidth=maxWidth
                OutlinedButton(onClick={open=true},modifier=field,shape=shape,
                    contentPadding=PaddingValues(horizontal=14.dp)) {
                    Row(Modifier.fillMaxWidth(),verticalAlignment=Alignment.CenterVertically) {
                        Text(value,Modifier.weight(1f),style=MaterialTheme.typography.bodyLarge,color=MaterialTheme.colorScheme.onSurface)
                        Icon(Icons.Default.ArrowDropDown,null,tint=Muted)
                    }
                }
                DropdownMenu(expanded=open,onDismissRequest={open=false},modifier=Modifier.width(fieldWidth)) {
                    options.forEach { option->
                        DropdownMenuItem(text={Text(option)},onClick={open=false;change(option)})
                    }
                }
            }
        } else OutlinedTextField(value,change,enabled=writable,singleLine=true,shape=shape,
            keyboardOptions=KeyboardOptions(keyboardType=if(tag in listOf("encoder-fps","encoder-bitrate","encoder-iframe_interval","encoder-quality"))
                KeyboardType.Decimal else KeyboardType.Text),modifier=field)
    }
}
