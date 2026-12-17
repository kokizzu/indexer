#!/usr/bin/env ruby

require 'fileutils'

Dir.glob('*/*/*').each do |fname|
    lname = fname.downcase
    next if lname.include? '_0tosort/'
    next unless lname.include? '/subs/' 
    if lname.end_with? '.srt' or 
        lname.end_with? '.idx' or 
        lname.end_with? '.sub'
        nfname = fname.gsub('/Subs/','/')
        puts "#{fname} #{nfname}"
        File.rename fname, nfname
    end
end

Dir.glob('*/*.srt').each do |nfname|
  s = nfname.downcase
  next if s.end_with? '_eng.srt'
  next if s.end_with? '_english.srt'
  if  s.end_with? '_afr.srt' or
      s.end_with? '_alb.srt' or
      s.end_with? '_arabic.srt' or
      s.end_with? '_aze.srt' or
      s.end_with? '_bak.srt' or
      s.end_with? '_baq.srt' or
      s.end_with? '_ben.srt' or
      s.end_with? '_bokmal.srt' or 
      s.end_with? '_bulgarian.srt' or
      s.end_with? '_bur.srt' or
      s.end_with? '_cat.srt' or
      s.end_with? '_chinese.srt' or
      s.end_with? '_czech.srt' or 
      s.end_with? '_danish.srt' or 
      s.end_with? '_deu.srt' or
      s.end_with? '_dutch.srt' or 
      s.end_with? '_elx.srt' or 
      s.end_with? '_epo.srt' or 
      s.end_with? '_estonian.srt' or 
      s.end_with? '_finnish.srt' or 
      s.end_with? '_fil.srt' or 
      s.end_with? '_fra.srt' or 
      s.end_with? '_french.srt' or 
      s.end_with? '_german.srt' or
      s.end_with? '_glg.srt' or 
      s.end_with? '_greek.srt' or 
      s.end_with? '_hebrew.srt' or 
      s.end_with? '_hin.srt' or 
      s.end_with? '_hrv.srt' or 
      s.end_with? '_hungarian.srt' or 
      s.end_with? '_ice.srt' or 
      s.end_with? '_italian.srt' or 
      s.end_with? '_japanese.srt' or
      s.end_with? '_kan.srt' or
      s.end_with? '_korean.srt' or
      s.end_with? '_lat.srt' or
      s.end_with? '_latvian.srt' or
      s.end_with? '_lithuanian.srt' or
      s.end_with? '_mac.srt' or
      s.end_with? '_may.srt' or
      s.end_with? '_mal.srt' or
      s.end_with? '_nld.srt' or
      s.end_with? '_nor.srt' or
      s.end_with? '_per.srt' or
      s.end_with? '_polish.srt' or 
      s.end_with? '_portuguese.srt' or 
      s.end_with? '_romanian.srt' or 
      s.end_with? '_russian.srt' or 
      s.end_with? '_slovenian.srt' or
      s.end_with? '_spanish.srt' or 
      s.end_with? '_sme.srt' or
      s.end_with? '_srp.srt' or
      s.end_with? '_slo.srt' or
      s.end_with? '_srp.srt' or
      s.end_with? '_swa.srt' or
      s.end_with? '_swedish.srt' or 
      s.end_with? '_tam.srt' or
      s.end_with? '_tel.srt' or
      s.end_with? '_thai.srt' or
      s.end_with? '_turkish.srt' or
      s.end_with? '_ukr.srt' or
      s.end_with? '_und.srt' or
      s.end_with? '_vietnamese.srt' or
      s.end_with? '_wel.srt' or
      s.end_with? '_zho.srt' or
      false
      puts "deleting #{nfname}"
      File.delete nfname
     end
end

$problems = []
$orignames = []
def problem filename, orig_fname
    $problems << filename
    $orignames << orig_fname

    # rename tosort dir
    tosort = "/_0tosort/"
    left = filename.split('/')[0] 
	FileUtils.mkdir_p(left + tosort + left)
    left += "/_0tosort/"
    `mv "#{filename}" "#{left}#{filename}"` rescue puts("FAILED moving #{filename}")
    `mv "#{orig_fname}" "#{left}#{orig_fname}"` rescue puts("FAILED moving #{orig_fname}")
end

Dir.glob('*').each do |fname|
    if fname.end_with? 'RARBG_DO_NOT_MIRROR.exe' or
    	fname.end_with? 'RARBG.txt' or 
    	fname.end_with? 'www.YTS.MX.jpg' or
    	fname.end_with? 'www.YTS.LT.jpg' or    	
    	fname.end_with? 'www.YTS.AM.jpg' or
    	fname.end_with? 'AhaShare.com.txt'
    	File.delete fname
    	next
    end
 end

Dir.glob('*').each do |fname|
    lname = fname.downcase
    next if File.file? fname
    next if lname.include? '_0tosort'
    next if lname.end_with? 'subs'
    next unless lname.count('/') == 1
    next if lname.length < 8
    nname = fname
        .gsub('.',' ')
        .gsub('KNiVES[rarbg]','')
        .gsub('[ra2021 rbg]','[rarbg]')
        .gsub('WASTE[rarbg]','')
        .gsub('XviD-SaM[ETRG]','')
        .gsub('GAZER[rarbg]','')
        .gsub('RUSTED[rarbg]','')
        .gsub('YAMG[rarbg]','')
        .gsub('AAC-RARBG','')
        .gsub('AAC-ETRG','')
        .gsub('x264-VXT','')
        .gsub('HEVC-zsewdc','')
        .gsub('XViD-ETRG','')
        .gsub('MP3-RARBG','')
        .gsub('XviD-HCEA','')
        .gsub('[YTS AG]','')
        .gsub('[YTS LT]','')
        .gsub('[YTS AM]','')
        .gsub('PiGNUS[rarbg]','')
        .gsub('GUACAMOLE[rarbg]','')
        .gsub('WEB h264-CAFFEiNE[rarbg]','')
        .gsub('BiPOLAR[ra2021 rbg]','')
        .gsub('BLiTZKRiEG[rarbg]','')
        .gsub('ROVERS[rarbg]','')
        .gsub('CAFFEiNE[rarbg]','')
        .gsub('BAE[rarbg]','')
        .gsub('MANiC[rarbg]','')
        .gsub('SOIGNEUR[rarbg]','')
        .gsub('WEBSCR NOGRP','')
        .gsub('VH-PROD[rarbg]','')
        .gsub('JustWatch[rarbg]','')
        .gsub('DiGiCo[rarbg]','')
        .gsub('FREEMAN[rarbg]','')
        .gsub('WEB 13[rarbg]','')
        .gsub('WEB h264-','')
        .gsub('h264-iNTENSO[rarbg]','')
        .gsub('AC3-RARBG','') 
        .gsub('AAC-VXT','')
        .gsub('Hive-CM8','')
        .gsub('RCDiVX[rarbg]','')
        .gsub('HDTV KETTLE','')
        .gsub('WaLMaRT[rarbg]','')
        .gsub('GETiT[rarbg]','')
        .gsub('WEB h264-BAE[rarbg]','')
        .gsub('HDTV CRiMSON[rarbg]','')
        .gsub('by vladtepes3176','')
        .gsub('MP3-XVID','')
        .gsub('MP3-FGT','')
        .gsub('Xvid-CRYS','') 
        .gsub('EN SUBS','')
        .gsub('ENSUBBED','')
        .gsub('iNTERNAL','')
        .gsub('WEB-DL ','')
        .gsub('h264-WEBTUBE','')
        .gsub('FESTiVAL DVDRiP','')
        .gsub('ESX[rarbg]','')
        .gsub('DVD Rip','')
        .gsub('Hive-CM8[oscars]','')
        .gsub('[AC3]-ETRG','')
        .gsub('juggs[ETRG]','')
        .gsub('CREEPSHOW[rarbg','')
        .gsub('WaLMaRT[ra2021 rbg','')
        .gsub('juggs{ETRG]','')
        .gsub('BiPOLAR[rarbg]','')
        .gsub('X264-TASTE[rarbg]','')
        .gsub('I2021 ON10','')
        .gsub('SaM[ETRG]','')
        .gsub('COCAIN[rarbg]','')
        .gsub('VETO[rarbg]','')
        .gsub('UNVEiL[rarbg]','')
        .gsub('ORBS[rarbg]','')
        .gsub('SURCODE[rarbg]','')
        .gsub('SNOW[rarbg]','')
        .gsub('DOCiLE[rarbg]','')
        .gsub('SCARE[rarbg]','')
        .gsub('iNTENSO[rarbg]','')
        .gsub('DARKFLiX[rarbg]','')
        .gsub('GalaxyRG[TGx]','')
        .gsub('PussyFoot[rarbg]','')
        .gsub('WEBRiP','')
        .gsub('DVDRIP','')
        .gsub('DvDrip','')
        .gsub('SWESUB','')
        .gsub('BluRay','')
        .gsub('H264','')
        .gsub('720p','')
        .gsub('ION10','')
        .gsub('10bit','')
        .gsub('1080p','')
        .gsub('AAC 5','')
        .gsub('1-MZON3','')
        .gsub('BDRip','')
        .gsub('WEBRip','')
        .gsub('HDRip','')
        .gsub('DVDRip','')
        .gsub('BrRip','')
        .gsub('BRRip','')
        .gsub('BRrip','')
        .gsub('scOrp','')
        .gsub('sujaidr','')
        .gsub('UNiQUE','')
        .gsub('BRRiP','')
        .gsub('BDRiP','')
        .gsub('Mantesh','')
        .gsub('XVID','')
        .gsub('TOPKEK','')
        .gsub('XviD','')
        .gsub('XViD','')
        .gsub('HDLiTE','')
        .gsub('YIFY','')
        .gsub('x264','')
        .gsub('x265','')
        .gsub('-FXG','')
        .gsub('DSCP','')
        .gsub(' FGT ','')
        .gsub('AC3-','')
        .gsub('juggs','')
        .gsub(' PROPER ','')
        .gsub('VXT','')
        .gsub('800MB','')
        .gsub('2014 2014','2014')
        .gsub('2021 2021','2021')
        .gsub('[] ','')
        .gsub(' ] [',' [')
        .gsub('[w0]',' [w0]')
        .gsub('[w0] ',' [w0]')
        .gsub('  [w0] ',' [w0]')
        .gsub(' -',' ')
        .gsub('  ',' ')
        .gsub(' Of ',' of ')
        .gsub(' And ',' and ')
        .gsub(' the ',' The ')
        .gsub(' In ',' in ')
        .gsub(' At ',' at ')
        .gsub(' By ',' by ')
        .gsub(' On ',' on ')
        .gsub(' for ',' For ')
        .strip
    nname = nname.gsub(/\[(?<year>\d{4})\]/){" #{$1} "}
    nname = nname.gsub(/\((?<year>\d{4})\)/){" #{$1} "}
    nname = nname.gsub(/\s\s+/,' ')
    if !(nname.include? 'next2watch' or
        nname.end_with? 'w0]' or
        nname.end_with? 'w1]' or
        nname.end_with? 'w2]' or
        nname.end_with? 'w3]' or
        nname.end_with? 'w4]' or
        nname.end_with? 'wX]' or
        nname.end_with? 'wXD]' or
        nname.end_with? '=shakycam' or
        nname.end_with? 'wE]')
        nname += ' [w0]'
    end
    if fname != nname 
        puts "#{fname} # #{nname}"
        File.rename fname, nname rescue problem(nname, fname)
    end
end

if $problems.length > 0 
    puts "Duplicate directories: "
    $problems.each do |fname|
        puts fname
    end
end
